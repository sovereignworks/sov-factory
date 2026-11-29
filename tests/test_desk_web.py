"""Live loopback HTTP integration tests for Room-1 SovDesk web cockpit."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sov_factory import desk_web, sov_desk


class DeskWebTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="desk-web-")
        self.addCleanup(td.cleanup)
        self.auth = sov_desk.HumanAuthority("desk-web-test-signing-key-2026", {"owner"})
        self.desk = sov_desk.SovDesk(Path(td.name) / "desk.db", authority=self.auth)
        self.srv = desk_web.make_server(self.desk, host="127.0.0.1", port=0)
        self.port = self.srv.server_port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def _req(self, method: str, path: str, body=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
        h = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, method=method, data=data, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_refuses_non_loopback_and_wildcard_bind(self):
        for bad in ("0.0.0.0", "::", "198.51.100.5", "example.com"):
            with self.assertRaises(ValueError):
                desk_web.make_server(self.desk, host=bad, port=0)

    def test_dns_rebinding_host_and_origin_guards(self):
        st_h, _ = self._req("GET", "/health", headers={"Host": "evil.example:28795"})
        self.assertEqual(st_h, 421)
        st_o, _ = self._req("GET", "/health", headers={"Origin": "http://evil.example"})
        self.assertEqual(st_o, 403)
        st_ok, body = self._req("GET", "/health")
        self.assertEqual(st_ok, 200)
        self.assertEqual(json.loads(body)["execution_power"], "none")

    def test_full_3_tier_http_flow_xss_escaping_and_hmac_gate(self):
        st, _ = self._req("POST", "/api/conversation", {"topic": "ideas", "speaker": "owner", "body": "<script>alert(1)</script>"})
        self.assertEqual(st, 201)
        st_html, html_doc = self._req("GET", "/")
        self.assertEqual(st_html, 200)
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertIn("&lt;script&gt;", html_doc)

        st_p, p_raw = self._req("POST", "/api/propose", {
            "kind": "skill", "title": "Keep modules small", "body": "Enforce 500-line ceiling.", "proposed_by": "agent:codex",
        })
        self.assertEqual(st_p, 201)
        pid = json.loads(p_raw)["proposal"]["proposal_id"]

        # Unauthenticated / forged promote rejected with 403
        st_bad, _ = self._req("POST", "/api/promote", {"proposal_id": pid}, headers={"X-Human-Actor": "owner", "X-Human-Token": "bad"})
        self.assertEqual(st_bad, 403)

        # Signed human promote succeeds, then signed human retire succeeds
        tok_p = self.auth.sign("promote", pid, "owner")
        st_go, _ = self._req("POST", "/api/promote", {"proposal_id": pid}, headers={"X-Human-Actor": "owner", "X-Human-Token": tok_p})
        self.assertEqual(st_go, 200)
        st_state, s_raw = self._req("GET", "/api/state")
        self.assertEqual(st_state, 200)
        self.assertEqual(len(json.loads(s_raw)["active"]), 1)

        tok_r = self.auth.sign("retire", pid, "owner")
        st_ret, _ = self._req("POST", "/api/retire", {"proposal_id": pid, "reason": "done"}, headers={"X-Human-Actor": "owner", "X-Human-Token": tok_r})
        self.assertEqual(st_ret, 200)
        self.assertEqual(json.loads(self._req("GET", "/api/state")[1])["active"], [])

    def test_oversized_payload_rejected_with_413(self):
        big = b"{" + b"a" * (desk_web.MAX_BODY_BYTES + 10) + b"}"
        st, _ = self._req("POST", "/api/conversation", body=big)
        self.assertEqual(st, 413)


    def test_malformed_source_entry_ids_returns_400(self):
        st, raw = self._req("POST", "/api/propose", {
            "kind": "skill", "title": "T", "body": "B", "proposed_by": "agent:codex", "source_entry_ids": 7,
        })
        self.assertEqual(st, 400)
        self.assertIn("source_entry_ids", raw)

    def test_ipv6_loopback_binding_and_health(self):
        try:
            srv6 = desk_web.make_server(self.desk, host="::1", port=0)
        except OSError:
            self.skipTest("IPv6 loopback unavailable in environment")
        port6 = srv6.server_port
        t6 = threading.Thread(target=srv6.serve_forever, daemon=True)
        t6.start()
        try:
            with urllib.request.urlopen(f"http://[::1]:{port6}/health", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])
        finally:
            srv6.shutdown()
            srv6.server_close()


if __name__ == "__main__":
    unittest.main()
