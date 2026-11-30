import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from sov_factory import size_gate
from sov_factory.systemd_deploy import make_systemd_deployer, pull_deploy_once, verify_live_proof, write_heartbeat
SHA = "a" * 40
OLD = "b" * 40
def _cp(cmd, out=""):
    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
class FakeRunner:
    def __init__(self, sha=SHA):
        self.sha = sha
        self.calls = []
    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), kw))
        if cmd[:3] == ["git", "ls-remote", "--exit-code"]: return _cp(cmd, f"{self.sha}\tmain\n")
        if cmd[:2] == ["git", "clone"]: Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
        return _cp(cmd)
class FailRunner(FakeRunner):
    def __init__(self, fail):
        super().__init__()
        self.fail = fail
    def __call__(self, cmd, **kw):
        if self.fail in cmd:
            self.calls.append((list(cmd), kw))
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed")
        return super().__call__(cmd, **kw)
class PullAndTomlTests(unittest.TestCase):
    def test_size_gate_toml(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "sov-program.toml").write_text("[limits]\nmax_src_lines = 123\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf): rc = size_gate.main([str(root)])
            self.assertEqual(rc, 0)
            self.assertIn("/123", buf.getvalue())
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(size_gate.main([td, "--from-program-toml"]), 2)
    def test_sudo_deployer(self):
        with self.assertRaises(ValueError):
            make_systemd_deployer({"live": Path(".")}, {"live": "client"}, use_sudo=True, runner=FakeRunner())
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "releases" / SHA).mkdir(parents=True)
            runner = FakeRunner()
            deploy = make_systemd_deployer({"live": base}, {"live": "sovworks-client"}, use_sudo=True, runner=runner)
            deploy("live", SHA)
            self.assertIn(["sudo", "-n", "systemctl", "restart", "sovworks-client"], [c for c, _ in runner.calls])
    def test_pull_deploy(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "app"
            hb = Path(td) / "hb.json"
            runner = FakeRunner()
            res = pull_deploy_once("https://example.invalid/r.git", "main", base, "sovworks-client", "http://x/health", heartbeat_path=hb, runner=runner, proof_fn=lambda e, s: (True, "ok"))
            self.assertEqual(res, {"ok": True, "changed": True, "rolled_back": False, "sha": SHA, "detail": "ok"})
            self.assertIn(["uv", "sync", "--frozen"], [c for c, _ in runner.calls])
            uv_kws = [kw for c, kw in runner.calls if c == ["uv", "sync", "--frozen"]]
            self.assertEqual(len(uv_kws), 1)
            self.assertEqual(uv_kws[0].get("cwd"), str(base / "releases" / SHA))
            self.assertEqual(json.loads(hb.read_text(encoding="utf-8"))["status"], "deployed")
    def test_pull_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "app"
            (base / "releases" / OLD).mkdir(parents=True)
            os.symlink(str(base / "releases" / OLD), str(base / "current"))
            hb = Path(td) / "hb.json"
            res = pull_deploy_once("https://example.invalid/r.git", "main", base, "sovworks-client", "http://x/health", heartbeat_path=hb, runner=FakeRunner(), proof_fn=lambda e, s: (False, "wrong git_sha"))
            self.assertFalse(res["ok"])
            self.assertTrue(res["rolled_back"])
            self.assertEqual(Path(os.readlink(base / "current")).name, OLD)
            self.assertEqual(json.loads(hb.read_text(encoding="utf-8"))["status"], "rolled_back")
    def test_failed_fetch_leaves_no_release(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "app"
            with self.assertRaises(RuntimeError):
                pull_deploy_once("https://example.invalid/r.git", "main", base, "sovworks-client", "http://x/health", runner=FailRunner("fetch"), proof_fn=lambda e, s: (True, "ok"))
            self.assertFalse((base / "releases" / SHA).exists())
    def test_failed_uv_sync_removes_release(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "app"
            runner = FailRunner("uv")
            with self.assertRaises(RuntimeError):
                pull_deploy_once("https://example.invalid/r.git", "main", base, "sovworks-client", "http://x/health", runner=runner, proof_fn=lambda e, s: (True, "ok"))
            self.assertFalse((base / "releases" / SHA).exists())
            uv_kws = [kw for c, kw in runner.calls if c == ["uv", "sync", "--frozen"]]
            self.assertEqual(len(uv_kws), 1)
            self.assertEqual(uv_kws[0].get("cwd"), str(base / "releases" / SHA))
    def test_existing_live_release_survives_unhealthy_check(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "app"
            (base / "releases" / SHA).mkdir(parents=True)
            os.symlink(str(base / "releases" / SHA), str(base / "current"))
            runner = FakeRunner()
            res = pull_deploy_once("https://example.invalid/r.git", "main", base, "sovworks-client", "http://x/health", runner=runner, proof_fn=lambda e, s: (False, "bad"))
            self.assertFalse(res["ok"])
            self.assertNotIn(["uv", "sync", "--frozen"], [c for c, _ in runner.calls])
            self.assertTrue((base / "releases" / SHA).is_dir())
    def test_first_deploy_rollback_stop(self):
        for fail_stop, expected in ((False, True), (True, False)):
            with tempfile.TemporaryDirectory() as td:
                base = Path(td) / "app"
                hb = Path(td) / "hb.json"
                runner = FailRunner("stop") if fail_stop else FakeRunner()
                res = pull_deploy_once("https://example.invalid/r.git", "main", base, "sovworks-client", "http://x/health", heartbeat_path=hb, runner=runner, proof_fn=lambda e, s: (False, "bad"))
                self.assertEqual(res["rolled_back"], expected)
                self.assertIn(["sudo", "-n", "systemctl", "stop", "sovworks-client"], [c for c, _ in runner.calls])
                self.assertEqual(json.loads(hb.read_text(encoding="utf-8"))["status"], "rolled_back" if expected else "rollback_failed")
    def test_verify_live(self):
        with tempfile.TemporaryDirectory() as td:
            hb = Path(td) / "hb.json"
            write_heartbeat(hb, {"status": "deployed"})
            proof = lambda e, s: (s == SHA, "ok" if s == SHA else "bad sha")
            self.assertTrue(verify_live_proof("http://x/health", SHA, heartbeat_path=hb, proof_fn=proof)[0])
            self.assertFalse(verify_live_proof("http://x/health", OLD, heartbeat_path=hb, proof_fn=proof)[0])
            data = json.loads(hb.read_text(encoding="utf-8"))
            data["epoch_s"] = int(time.time()) - 10000
            hb.write_text(json.dumps(data), encoding="utf-8")
            self.assertFalse(verify_live_proof("http://x/health", SHA, heartbeat_path=hb, proof_fn=proof)[0])
if __name__ == "__main__":
    unittest.main()
