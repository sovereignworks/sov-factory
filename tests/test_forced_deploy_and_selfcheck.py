"""Tests for forced deploy and selfcheck."""
import fcntl, io, subprocess, tarfile, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
from sov_factory.systemd_deploy import parse_forced_deploy_sha, run_selfcheck, safe_extract_tar_gz, tarball_deploy_once


def _tar(items):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for info, data in items:
            if data is None:
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf


class ForcedDeployTests(unittest.TestCase):
    def test_parse_forced_deploy_sha(self):
        sha = "a" * 40
        self.assertEqual(parse_forced_deploy_sha(f"sovworks-deploy {sha}"), sha)
        for bad in ("sovworks-deploy abc", f"sovworks-deploy {sha} extra", f"sovworks-deploy {sha}" + chr(59) + "id", "deploy " + sha):
            with self.assertRaises(ValueError):
                parse_forced_deploy_sha(bad)

    def test_safe_extract_rejects_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            with self.assertRaises(ValueError):
                safe_extract_tar_gz(_tar([(tarfile.TarInfo("../escape.txt"), b"x")]), dest)
            link = tarfile.TarInfo("link.txt")
            link.type = tarfile.SYMTYPE
            link.linkname = "target.txt"
            with self.assertRaises(ValueError):
                safe_extract_tar_gz(_tar([(link, None)]), dest)

    def test_tarball_deploy_and_rollback(self):
        sha_a, sha_b = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            calls = []
            state = {"ok": True}
            def run(cmd, capture_output=True, text=True, timeout=None, cwd=None):
                calls.append((cmd, cwd))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            proof = lambda env, expected: (state["ok"], "proof")
            good = tarball_deploy_once(sha_a, _tar([(tarfile.TarInfo("app.py"), b"ok\n")]), base, "svc.service", "http://health.invalid", use_sudo=False, runner=run, proof_fn=proof)
            self.assertTrue(good["ok"])
            self.assertEqual((base / "releases" / sha_a / ".git_sha").read_text(encoding="utf-8"), sha_a + "\n")
            self.assertEqual((base / "expected.sha").read_text(encoding="utf-8"), sha_a + "\n")
            self.assertTrue(any(cmd[1:] == ["sync", "--frozen"] and cwd == str(base / "releases" / sha_a) for cmd, cwd in calls))
            self.assertEqual((base / "current").resolve().name, sha_a)
            state["ok"] = False
            bad = tarball_deploy_once(sha_b, _tar([(tarfile.TarInfo("app.py"), b"bad\n")]), base, "svc.service", "http://health.invalid", use_sudo=False, runner=run, proof_fn=proof)
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["rolled_back"])
            self.assertEqual((base / "current").resolve().name, sha_a)

    def test_run_selfcheck_pushes_up_and_down(self):
        sha = "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            expected = Path(tmp) / "expected.sha"
            expected.write_text(sha + "\n", encoding="utf-8")
            kuma = Path(tmp) / "kuma.env"
            kuma.write_text("KUMA_PUSH_URL=https://push.invalid/token\n", encoding="utf-8")
            pushes = []
            out = io.StringIO()
            with redirect_stdout(out):
                ok, _detail = run_selfcheck("http://health.invalid", expected, kuma_env_path=kuma, proof_fn=lambda env, exp: (True, "ok"), push_fn=pushes.append)
            self.assertTrue(ok)
            self.assertIn("status=up", pushes[-1])
            self.assertIn(sha[:12], pushes[-1])
            ok, _detail = run_selfcheck("http://health.invalid", expected, kuma_env_path=kuma, proof_fn=lambda env, exp: (False, "git_sha mismatch"), push_fn=pushes.append)
            self.assertFalse(ok)
            self.assertIn("status=down", pushes[-1])
            self.assertNotIn("push.invalid", out.getvalue())

    def test_tarball_deploy_lock_blocks_overlap(self):
        sha = "d" * 40
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            base.mkdir(parents=True)
            with (base / ".deploy.lock").open("a+") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, "deploy already in progress"):
                    tarball_deploy_once(sha, _tar([(tarfile.TarInfo("app.py"), b"x\n")]), base, "svc.service", "http://health.invalid", use_sudo=False, runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "", ""), proof_fn=lambda env, exp: (True, "proof"))
            self.assertFalse((base / "releases" / sha).exists())
