"""Atomic Linux symlink + systemd deploy and HTTP /health proof_of_life adapters for release_flow."""
from __future__ import annotations

import argparse, json, os, re, shutil, subprocess, sys, tarfile, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
try: import fcntl
except ImportError: fcntl = None

SHA_RE, UNIT_RE, HEX_SHA_RE, FULL_SHA_RE, DEPLOY_CMD_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$"), re.compile(r"^[A-Za-z0-9_.@-]{1,128}$"), re.compile(r"^[0-9a-f]{7,40}$"), re.compile(r"^[0-9a-f]{40}$"), re.compile(r"sovworks-deploy ([0-9a-f]{40})")


def validate_release_id(sha: str) -> str:
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or ".." in sha: raise ValueError(f"unsafe release id refused: {sha!r}")
    return sha


def validate_unit_name(unit: str) -> str:
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit) or unit.startswith("-"): raise ValueError(f"unsafe systemd unit name refused: {unit!r}")
    return unit


def _atomic_link_raw(base: Path, raw_target: str) -> None:
    tmp_link, current_link = base / f".current.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}", base / "current"
    os.symlink(raw_target, str(tmp_link))
    try:
        os.replace(str(tmp_link), str(current_link))
    except Exception:
        if tmp_link.is_symlink(): tmp_link.unlink()
        raise


def atomic_symlink_swap(base_dir: Path, release_id: str) -> Path:
    rid = validate_release_id(release_id)
    base = Path(base_dir).resolve()
    target = (base / "releases" / rid).resolve()
    if target.parent != (base / "releases").resolve() or not target.is_dir(): raise FileNotFoundError(f"release directory missing or outside releases/: {target}")
    _atomic_link_raw(base, str(target))
    return target


def make_systemd_deployer(env_dirs: dict[str, Path], env_units: dict[str, str], *, user_scope: bool = True, use_sudo: bool = False, runner=subprocess.run, restart_timeout_s: int = 30):
    for unit in env_units.values():
        validate_unit_name(unit)
        if use_sudo and not unit.startswith("sovworks-"): raise ValueError(f"sovworks- prefix required with sudo: {unit!r}")
    def _systemctl(action: str, unit: str) -> subprocess.CompletedProcess:
        cmd = ["sudo", "-n", "systemctl", action, unit] if use_sudo else ["systemctl"] + (["--user"] if user_scope else []) + [action, unit]
        return runner(cmd, capture_output=True, text=True, timeout=restart_timeout_s)
    def _deploy(env: str, sha: str) -> dict[str, Any]:
        if env not in env_dirs or env not in env_units: raise ValueError(f"unknown deploy environment: {env!r}")
        base, current_link = Path(env_dirs[env]).resolve(), Path(env_dirs[env]).resolve() / "current"
        prev_raw = os.readlink(current_link) if current_link.is_symlink() else None
        prev_valid_dir = bool(prev_raw is not None and current_link.exists() and current_link.is_dir())
        target, unit = atomic_symlink_swap(base, sha), validate_unit_name(env_units[env])
        def _stop_unit() -> str:
            try:
                st = _systemctl("stop", unit)
                return "service stopped" if st.returncode == 0 else f"service stop rc={st.returncode}"
            except (subprocess.TimeoutExpired, OSError) as exc:
                return f"service stop error={exc}"
        def _recover_prior_state() -> str:
            if prev_raw is None:
                if current_link.is_symlink(): current_link.unlink()
                return f"absent symlink removed; {_stop_unit()}"
            _atomic_link_raw(base, prev_raw)
            if not prev_valid_dir: return f"prior dangling symlink restored; {_stop_unit()}"
            try: _systemctl("reset-failed", unit)
            except (subprocess.TimeoutExpired, OSError): pass
            try:
                rec = _systemctl("restart", unit)
                return "prior symlink restored and previous service restarted" if rec.returncode == 0 else f"prior symlink restored; recovery restart rc={rec.returncode}"
            except (subprocess.TimeoutExpired, OSError) as exc:
                return f"prior symlink restored; recovery restart error={exc}"
        try:
            proc = _systemctl("restart", unit)
            if proc.returncode != 0: raise RuntimeError(f"systemctl restart {unit} exited {proc.returncode} ({proc.stderr.strip()}); {_recover_prior_state()}")
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RuntimeError(f"systemctl restart {unit} failed/timed out ({exc}); {_recover_prior_state()}") from exc
        return {"env": env, "sha": sha, "target": str(target), "unit": unit}
    return _deploy


def make_http_health_proof(env_urls: dict[str, str], *, expected_service: str | None = None, sha_field: str | None = None, retries: int = 12, delay_s: float = 0.25, timeout_s: float = 3.0):
    def _proof(env: str, sha: str) -> tuple[bool, str]:
        if env not in env_urls: return False, f"unknown proof environment: {env!r}"
        url, last_err = env_urls[env], "no attempts"
        for attempt in range(max(1, retries)):
            try:
                with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                    body, status = json.loads(resp.read().decode("utf-8")), resp.status
                if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
                    last_err = f"unhealthy status={status} body={str(body)[:200]}"
                elif expected_service and body.get("service") != expected_service:
                    last_err = f"unexpected service={body.get('service')!r}"
                elif sha_field and body.get(sha_field) != sha:
                    last_err = f"{sha_field}={body.get(sha_field)!r} != expected {sha!r}"
                else:
                    return True, f"HTTP 200 ok ({url})"
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < retries: time.sleep(delay_s)
        return False, last_err
    return _proof


def check_disk_headroom(paths: tuple[Path, ...], min_free_mb: int = 256) -> tuple[bool, str]:
    need = int(min_free_mb) * 1048576
    for raw in paths:
        probe = Path(raw)
        while not probe.exists(): probe = probe.parent
        if shutil.disk_usage(probe).free < need: return False, f"low disk on {raw}: < {min_free_mb}MB free"
    return True, f"disk ok (>={min_free_mb}MB free)"


def write_heartbeat(path: Path, payload: dict[str, Any]) -> None:
    target, now = Path(path), datetime.now(timezone.utc)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps({**payload, "ts": now.isoformat(), "epoch_s": int(now.timestamp())}, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


def _sync_and_activate(base, unit, sha, health_url, prepare, *, use_sudo, user_scope, heartbeat_path, min_free_mb, sync_timeout_s, runner, proof_fn, uv_cmd, disk_hb=None):
    ok, detail = check_disk_headroom(((base := Path(base)), Path("/tmp")), min_free_mb)
    if not ok:
        if disk_hb is not None: disk_hb()
        raise RuntimeError(detail)
    base.mkdir(parents=True, exist_ok=True)
    with (base / ".deploy.lock").open("a+") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB) if fcntl is not None else None
        except BlockingIOError:
            raise RuntimeError("deploy already in progress")
        (releases := base / "releases").mkdir(parents=True, exist_ok=True)
        rel_dir, stage = releases / sha, releases / f".stage-{sha}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        created = prepare(stage, rel_dir)
        if created:
            try:
                proc = runner([*uv_cmd, "sync", "--frozen"], capture_output=True, text=True, timeout=sync_timeout_s, cwd=str(rel_dir))
                if proc.returncode != 0: raise RuntimeError(f"command failed rc={proc.returncode}: uv sync failed {getattr(proc, 'stderr', '')}")
            except Exception:
                shutil.rmtree(rel_dir, ignore_errors=True)
                raise
        return _activate_release(base, unit, sha, health_url, use_sudo=use_sudo, user_scope=user_scope, heartbeat_path=heartbeat_path, runner=runner, proof_fn=proof_fn)
def pull_deploy_once(repo_url: str, ref: str, base_dir: Path, unit: str, health_url: str, *, use_sudo: bool = True, user_scope: bool = False, heartbeat_path: Path | None = None, min_free_mb: int = 256, git_timeout_s: int = 45, sync_timeout_s: int = 180, runner=subprocess.run, proof_fn=None) -> dict[str, Any]:
    validate_unit_name(unit)
    if use_sudo and not unit.startswith("sovworks-"): raise ValueError(f"sovworks- prefix required with sudo: {unit!r}")
    base, proof = Path(base_dir), proof_fn or make_http_health_proof({"live": health_url}, sha_field="git_sha")
    _hb = lambda status, sha="": write_heartbeat(heartbeat_path, {"status": status, "sha": sha, "unit": unit}) if heartbeat_path is not None else None
    def _checked(cmd: list[str], timeout: int, **kw: Any) -> Any:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, **kw)
        if proc.returncode != 0: raise RuntimeError(f"command failed rc={proc.returncode}: {' '.join(cmd)} {getattr(proc, 'stderr', '')}")
        return proc
    if repo_url.startswith("-") or ref.startswith("-"): raise ValueError("unsafe repo_url or ref refused")
    ls = _checked(["git", "ls-remote", "--exit-code", "--", repo_url, ref], git_timeout_s)
    sha = ((ls.stdout or "").split() or [""])[0].lower()
    if not HEX_SHA_RE.fullmatch(sha): raise ValueError(f"unresolved non-hex ref {ref!r}: {sha!r}")
    if (base / "current").is_symlink() and Path((base / "current").resolve()).name == sha and proof("live", sha)[0]:
        _hb("up_to_date", sha)
        return {"ok": True, "changed": False, "sha": sha}
    def _prepare(stage: Path, rel_dir: Path) -> bool:
        if rel_dir.is_dir(): return False
        try:
            _checked(["git", "clone", "--depth", "1", "--", repo_url, str(stage)], git_timeout_s)
            _checked(["git", "-C", str(stage), "fetch", "--depth", "1", "origin", sha], git_timeout_s)
            _checked(["git", "-C", str(stage), "checkout", "--detach", sha], git_timeout_s)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        os.replace(stage, rel_dir)
        return True
    return _sync_and_activate(base, unit, sha, health_url, _prepare, use_sudo=use_sudo, user_scope=user_scope, heartbeat_path=heartbeat_path, min_free_mb=min_free_mb, sync_timeout_s=sync_timeout_s, runner=runner, proof_fn=proof_fn, uv_cmd=("uv",), disk_hb=lambda: _hb("disk_low"))


def verify_live_proof(health_url: str, expected_sha: str, *, heartbeat_path: Path | None = None, max_heartbeat_age_s: int = 600, check_paths: tuple[Path, ...] = (), min_free_mb: int = 256, proof_fn=None) -> tuple[bool, str]:
    ok, detail = (proof_fn or make_http_health_proof({"live": health_url}, sha_field="git_sha"))("live", expected_sha)
    if not ok: return False, detail
    if heartbeat_path is not None and (hb := Path(heartbeat_path)):
        if not hb.is_file(): return False, f"heartbeat missing: {hb}"
        try:
            data = json.loads(hb.read_text(encoding="utf-8"))
            stamp = float(data["epoch_s"]) if isinstance(data, dict) and "epoch_s" in data else hb.stat().st_mtime
        except (OSError, ValueError, TypeError) as exc: return False, f"heartbeat unreadable: {exc}"
        if max(time.time() - stamp, time.time() - hb.stat().st_mtime) > max_heartbeat_age_s: return False, f"heartbeat stale: > {max_heartbeat_age_s}s old"
    disk_ok, disk_detail = check_disk_headroom(check_paths, min_free_mb) if check_paths else (True, "")
    return (True, detail) if disk_ok else (False, disk_detail)

def parse_forced_deploy_sha(orig_cmd: str) -> str:
    match = DEPLOY_CMD_RE.fullmatch(orig_cmd.strip()) if isinstance(orig_cmd, str) else None
    if match is None: raise ValueError("forced deploy command refused")
    return match.group(1)


def safe_extract_tar_gz(stream, dest: Path, *, max_files: int = 5000, max_bytes: int = 100_000_000) -> None:
    (root := Path(dest).resolve()).mkdir(parents=True, exist_ok=True)
    count, total = 0, 0
    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            count, total = count + 1, total + max(member.size, 0)
            name = Path(member.name)
            if count > max_files or total > max_bytes or name.is_absolute() or ".." in name.parts or member.issym() or member.islnk() or member.isfifo() or member.isdev() or not (member.isfile() or member.isdir()): raise ValueError(f"unsafe tar member refused: {member.name!r}")
            target = (root / member.name).resolve()
            if target != root and root not in target.parents: raise ValueError(f"tar member escapes destination: {member.name!r}")
            archive.extract(member, path=root, filter="data")


def _activate_release(base: Path, unit: str, sha: str, health_url: str, *, use_sudo: bool, user_scope: bool, heartbeat_path: Path | None, runner, proof_fn) -> dict[str, Any]:
    base, proof = Path(base), proof_fn or make_http_health_proof({"live": health_url}, sha_field="git_sha")
    _hb = lambda status, value=sha: write_heartbeat(heartbeat_path, {"status": status, "sha": value, "unit": unit}) if heartbeat_path is not None else None
    _ctl = lambda action: runner((["sudo", "-n", "systemctl", action, unit] if use_sudo else ["systemctl"] + (["--user"] if user_scope else []) + [action, unit]), capture_output=True, text=True, timeout=30)
    current = base / "current"
    prev_raw = os.readlink(current) if current.is_symlink() else None
    (deployer := make_systemd_deployer({"live": base}, {"live": unit}, user_scope=user_scope, use_sudo=use_sudo, runner=runner))("live", sha)
    ok, detail = proof("live", sha)
    if ok:
        _hb("deployed")
        return {"ok": True, "changed": True, "rolled_back": False, "sha": sha, "detail": detail}
    rolled_back = False
    try:
        if prev_raw is not None:
            deployer("live", Path(prev_raw).name)
            rolled_back = True
        else:
            if current.is_symlink(): current.unlink()
            rolled_back = _ctl("stop").returncode == 0
    except Exception:
        pass
    _hb("rolled_back" if rolled_back else "rollback_failed")
    return {"ok": False, "changed": True, "rolled_back": rolled_back, "sha": sha, "detail": detail}


def tarball_deploy_once(sha: str, tar_stream, base_dir: Path, unit: str, health_url: str, *, use_sudo: bool = True, user_scope: bool = False, heartbeat_path: Path | None = None, min_free_mb: int = 256, sync_timeout_s: int = 180, runner=subprocess.run, proof_fn=None) -> dict[str, Any]:
    if not isinstance(sha, str) or not FULL_SHA_RE.fullmatch(sha): raise ValueError(f"exact 40-char hex sha required: {sha!r}")
    validate_unit_name(unit)
    if use_sudo and not unit.startswith("sovworks-"): raise ValueError(f"sovworks- prefix required with sudo: {unit!r}")
    base = Path(base_dir)
    def _prepare(stage: Path, rel_dir: Path) -> bool:
        try:
            safe_extract_tar_gz(tar_stream, stage)
            (stage / ".git_sha").write_text(f"{sha}\n", encoding="utf-8")
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        if rel_dir.is_dir():
            shutil.rmtree(stage, ignore_errors=True)
            return False
        try:
            os.replace(stage, rel_dir)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        return True
    result = _sync_and_activate(base, unit, sha, health_url, _prepare, use_sudo=use_sudo, user_scope=user_scope, heartbeat_path=heartbeat_path, min_free_mb=min_free_mb, sync_timeout_s=sync_timeout_s, runner=runner, proof_fn=proof_fn, uv_cmd=(shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv"),))
    if result.get("ok"):
        tmp = base / f".expected.sha.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        tmp.write_text(f"{sha}\n", encoding="utf-8")
        os.replace(tmp, base / "expected.sha")
    return result


def run_selfcheck(health_url: str, expected_sha_file: Path, *, kuma_env_path: Path | None = None, heartbeat_path: Path | None = None, max_heartbeat_age_s: int = 1800, check_paths: tuple[Path, ...] = (), min_free_mb: int = 256, proof_fn=None, push_fn=None) -> tuple[bool, str]:
    try:
        expected_sha = Path(expected_sha_file).read_text(encoding="utf-8").strip()
        if not FULL_SHA_RE.fullmatch(expected_sha): raise ValueError("expected sha is not 40-char hex")
    except (OSError, ValueError) as exc:
        return False, f"expected sha unreadable: {exc}"
    ok, detail = verify_live_proof(health_url, expected_sha, heartbeat_path=heartbeat_path, max_heartbeat_age_s=max_heartbeat_age_s, check_paths=check_paths, min_free_mb=min_free_mb, proof_fn=proof_fn)
    if kuma_env_path is not None and Path(kuma_env_path).is_file():
        try:
            push_url = next((line.split("=", 1)[1].strip().strip("\"'") for line in Path(kuma_env_path).read_text(encoding="utf-8").splitlines() if line.partition("=")[0].strip() == "KUMA_PUSH_URL"), "")
            if push_url:
                url = f"{push_url}{'&' if '?' in push_url else '?'}status={'up' if ok else 'down'}&msg={expected_sha[:12] if ok else urllib.parse.quote(detail[:80], safe='')}"
                push_fn(url) if push_fn is not None else urllib.request.urlopen(url, timeout=10).close()
        except Exception:
            return ok, f"{detail} (kuma push failed)"
    return ok, detail


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pull deploy and live proof")
    sub = ap.add_subparsers(dest="cmd", required=True)
    specs = {"pull": (("--repo-url", "--ref", "--base-dir", "--unit", "--health-url"), (("--heartbeat-path", {}), ("--min-free-mb", {"type": int, "default": 256}), ("--no-sudo", {"dest": "use_sudo", "action": "store_false", "default": True}))), "verify-live": (("--health-url", "--expected-sha"), (("--heartbeat-path", {}), ("--max-heartbeat-age-s", {"type": int, "default": 600}), ("--check-path", {"action": "append", "default": []}))), "deploy-stdin": (("--base-dir", "--unit", "--health-url"), (("--orig-cmd", {}), ("--heartbeat-path", {}), ("--min-free-mb", {"type": int, "default": 256}), ("--no-sudo", {"dest": "use_sudo", "action": "store_false", "default": True}))), "selfcheck": (("--health-url", "--expected-sha-file"), (("--kuma-env", {}), ("--heartbeat-path", {}), ("--max-heartbeat-age-s", {"type": int, "default": 1800}), ("--check-path", {"action": "append", "default": []})))}
    for name, (required, optional) in specs.items():
        parser = sub.add_parser(name)
        for arg in required: parser.add_argument(arg, required=True)
        for arg, kwargs in optional: parser.add_argument(arg, **kwargs)
    args = ap.parse_args(argv)
    hb = Path(args.heartbeat_path) if getattr(args, "heartbeat_path", None) else None
    try:
        if args.cmd == "pull":
            result = pull_deploy_once(args.repo_url, args.ref, Path(args.base_dir), args.unit, args.health_url, use_sudo=args.use_sudo, heartbeat_path=hb, min_free_mb=args.min_free_mb)
        elif args.cmd == "deploy-stdin":
            result = tarball_deploy_once(parse_forced_deploy_sha(args.orig_cmd or os.environ.get("SSH_ORIGINAL_COMMAND", "")), sys.stdin.buffer, Path(args.base_dir), args.unit, args.health_url, use_sudo=args.use_sudo, heartbeat_path=hb, min_free_mb=args.min_free_mb)
        else:
            result = None
        if result is not None:
            print(json.dumps(result, sort_keys=True))
            return 0 if result.get("ok") else 1
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"{args.cmd} failed: {exc}", file=sys.stderr)
        return 1
    if args.cmd == "selfcheck":
        ok, detail = run_selfcheck(args.health_url, Path(args.expected_sha_file), kuma_env_path=Path(args.kuma_env) if args.kuma_env else None, heartbeat_path=hb, max_heartbeat_age_s=args.max_heartbeat_age_s, check_paths=tuple(Path(p) for p in args.check_path))
    else:
        ok, detail = verify_live_proof(args.health_url, args.expected_sha, heartbeat_path=hb, max_heartbeat_age_s=args.max_heartbeat_age_s, check_paths=tuple(Path(p) for p in args.check_path))
    print(detail)
    return 0 if ok else 1


if __name__ == "__main__": sys.exit(main())
