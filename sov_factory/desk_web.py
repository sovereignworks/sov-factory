"""Thin, zero-dependency loopback HTTP cockpit for Room-1 SovDesk (zero execution power).

Security boundaries:
- Strictly loopback-only bind (127.0.0.1 / ::1 / localhost); refuses non-loopback and wildcard hosts.
- Enforces DNS-rebinding Host (421) and Origin (403) checks on every request.
- Caps JSON request body size (64 KiB) to prevent memory exhaustion.
- Tier 1 (conversations) and Tier 2 (proposals) have ZERO active authority.
- Tier 3 (/api/promote, /api/retire) require valid HMAC-SHA256 HumanAuthority headers (403 otherwise).
- Physically exposes ZERO shell, file-write, PR-merge, or deploy endpoints.
"""
from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import socket
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from sov_factory import sov_desk

MAX_BODY_BYTES = 65_536


def _canonical_loopback(host: str) -> str:
    cleaned = (host or "").strip()
    if cleaned.lower() == "localhost":
        return "localhost"
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(f"sov-desk only binds to loopback hosts, refused {host!r}") from exc
    if not ip.is_loopback:
        raise ValueError(f"sov-desk only binds to loopback hosts, refused {host!r}")
    return ip.compressed


def _host_token(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    return f"[{ip.compressed}]" if ip.version == 6 else ip.compressed


def _allowed_hosts_for(canonical_host: str) -> set[str]:
    tok = _host_token(canonical_host)
    return {"127.0.0.1", "localhost", "[::1]", tok}


def _strip_port(host_header: str) -> str:
    val = host_header.strip().lower()
    if val.startswith("["):
        end = val.find("]")
        return val[: end + 1] if end != -1 else val
    return val.split(":", 1)[0]


def _render_dashboard(desk: sov_desk.SovDesk) -> bytes:
    convs = desk.list_conversations(limit=30)
    with desk._conn() as c:
        proposed = [dict(r) for r in c.execute("SELECT * FROM proposals WHERE status='proposed' ORDER BY created_at DESC LIMIT 30").fetchall()]
    active = desk.list_active()

    def li(title: str, sub: str) -> str:
        return f"<li><strong>{html.escape(title)}</strong> — {html.escape(sub)}</li>"

    conv_html = "".join(li(f"[{r['topic']}] {r['speaker']}", r["body"][:200]) for r in convs) or "<li>None yet.</li>"
    prop_html = "".join(li(f"{r['proposal_id']} ({r['kind']})", f"{r['title']}: {r['body'][:160]}") for r in proposed) or "<li>No pending drafts.</li>"
    act_html = "".join(li(f"{r['proposal_id']} ({r['kind']})", f"{r['title']} [confirmed by {r['confirmed_by']}]") for r in active) or "<li>No active rules/skills.</li>"

    page = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<title>SovDesk — Room 1 Idea &amp; Strategy Desk</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;}"
        "h1,h2{margin-top:1.5rem;} .badge{background:#eef;padding:.2rem .5rem;border-radius:4px;font-size:.85rem;}</style></head>"
        "<body><h1>SovDesk <span class='badge'>Room 1 · Zero Execution Power</span></h1>"
        "<p>Conversations and Proposed Drafts have <strong>zero runtime authority</strong>. "
        "Only authenticated human promotion activates Tier 3 items.</p>"
        f"<h2>Tier 1 · Conversations (Zero Authority)</h2><ul>{conv_html}</ul>"
        f"<h2>Tier 2 · Proposed Drafts (Awaiting Human Promote)</h2><ul>{prop_html}</ul>"
        f"<h2>Tier 3 · Active Promoted Items</h2><ul>{act_html}</ul>"
        "</body></html>"
    )
    return page.encode("utf-8")


def make_server(desk: sov_desk.SovDesk, *, host: str = "127.0.0.1", port: int = 28795) -> ThreadingHTTPServer:
    canonical = _canonical_loopback(host)
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError(f"invalid port: {port!r}")
    allowed_hosts = _allowed_hosts_for(canonical)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet test logs
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _check_security_headers(self) -> bool:
            host_hdr = self.headers.get("Host") or ""
            if _strip_port(host_hdr) not in allowed_hosts:
                self._send_json(421, {"ok": False, "error": "invalid_host"})
                return False
            origin = self.headers.get("Origin")
            if origin:
                parsed = urllib.parse.urlparse(origin)
                if parsed.scheme not in ("http", "https") or _strip_port(parsed.netloc) not in allowed_hosts:
                    self._send_json(403, {"ok": False, "error": "invalid_origin"})
                    return False
            return True

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "error": "payload_too_large"})
                return None
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return None
            if not isinstance(data, dict):
                self._send_json(400, {"ok": False, "error": "json_object_required"})
                return None
            return data

        def do_GET(self) -> None:
            if not self._check_security_headers():
                return
            path = urllib.parse.urlparse(self.path).path
            if path == "/":
                body = _render_dashboard(desk)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/health":
                self._send_json(200, {"ok": True, "service": "sov-desk", "execution_power": "none"})
                return
            if path == "/api/state":
                self._send_json(200, {
                    "ok": True,
                    "conversations": desk.list_conversations(limit=50),
                    "active": desk.list_active(),
                })
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_security_headers():
                return
            path = urllib.parse.urlparse(self.path).path
            data = self._read_json()
            if data is None:
                return
            try:
                if path == "/api/conversation":
                    row = desk.record_conversation(str(data["topic"]), str(data["speaker"]), str(data["body"]))
                    self._send_json(201, {"ok": True, "entry": row})
                    return
                if path == "/api/propose":
                    raw_ids = data.get("source_entry_ids", [])
                    if not isinstance(raw_ids, list) or not all(isinstance(x, str) for x in raw_ids):
                        self._send_json(400, {"ok": False, "error": "invalid_field:source_entry_ids"})
                        return
                    row = desk.propose(
                        str(data["kind"]),
                        str(data["title"]),
                        str(data["body"]),
                        proposed_by=str(data["proposed_by"]),
                        source_entry_ids=raw_ids,
                    )
                    self._send_json(201, {"ok": True, "proposal": row})
                    return
                if path == "/api/promote":
                    actor = (self.headers.get("X-Human-Actor") or "").strip()
                    token = (self.headers.get("X-Human-Token") or "").strip()
                    row = desk.promote(str(data["proposal_id"]), confirmed_by=actor, auth_token=token)
                    self._send_json(200, {"ok": True, "proposal": row})
                    return
                if path == "/api/retire":
                    actor = (self.headers.get("X-Human-Actor") or "").strip()
                    token = (self.headers.get("X-Human-Token") or "").strip()
                    row = desk.retire(
                        str(data["proposal_id"]),
                        retired_by=actor,
                        auth_token=token,
                        reason=str(data.get("reason") or ""),
                    )
                    self._send_json(200, {"ok": True, "proposal": row})
                    return
            except KeyError as exc:
                self._send_json(400, {"ok": False, "error": f"missing_field:{exc.args[0]}"})
                return
            except sov_desk.DeskPolicyError as exc:
                self._send_json(403, {"ok": False, "error": "policy_refused", "message": str(exc)})
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

    is_v6 = False
    try:
        is_v6 = ipaddress.ip_address(canonical).version == 6
    except ValueError:
        is_v6 = False
    if is_v6:
        class _IPv6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6
        return _IPv6Server((canonical, port), Handler)
    return ThreadingHTTPServer((canonical, port), Handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Room-1 SovDesk loopback web cockpit")
    ap.add_argument("--db", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=28795)
    ap.add_argument("--humans", default="maintainer", help="Comma-separated allowed human identities")
    args = ap.parse_args(argv)
    secret = os.environ.get("SOV_DESK_HUMAN_SECRET") or ""
    auth = sov_desk.HumanAuthority(secret, {h.strip() for h in args.humans.split(",") if h.strip()})
    desk = sov_desk.SovDesk(Path(args.db), authority=auth)
    srv = make_server(desk, host=args.host, port=args.port)
    print(f"SovDesk listening on http://{args.host}:{srv.server_port}/ (loopback-only, zero execution power)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
