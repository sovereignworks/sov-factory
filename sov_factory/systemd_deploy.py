"""Atomic Linux symlink + systemd deploy and HTTP /health proof_of_life adapters for release_flow."""
from __future__ import annotations

import argparse, shutil, sys
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")
HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


def validate_release_id(sha: str) -> str:
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or ".." in sha:
        raise ValueError(f"unsafe release id refused: {sha!r}")
    return sha


def validate_unit_name(unit: str) -> str:
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit) or unit.startswith("-"):
        raise ValueError(f"unsafe systemd unit name refused: {unit!r}")
    return unit


def _atomic_link_raw(base: Path, raw_target: str) -> None:
    tmp_link = base / f".current.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    current_link = base / "current"
    os.symlink(raw_target, str(tmp_link))
    try:
        os.replace(str(tmp_link), str(current_link))
    except Exception:
        if tmp_link.is_symlink():
            tmp_link.unlink()
        raise


def atomic_symlink_swap(base_dir: Path, release_id: str) -> Path:
    """Atomically switch <base_dir>/current -> <base_dir>/releases/<release_id> via rename(2)."""
    rid = validate_release_id(release_id)
    base = Path(base_dir).resolve()
    target = (base / "releases" / rid).resolve()
    releases_root = (base / "releases").resolve()
    if target.parent != releases_root or not target.is_dir():
        raise FileNotFoundError(f"release directory missing or outside releases/: {target}")
    _atomic_link_raw(base, str(target))
    return target


def make_systemd_deployer(
    env_dirs: dict[str, Path],
    env_units: dict[str, str],
    *,
    user_scope: bool = True,
    use_sudo: bool = False,
    runner=subprocess.run,
    restart_timeout_s: int = 30,
):
    """Build a deploy_fn(env, sha) that restores exact prior symlink state & recovers service on restart failure."""
    for unit in env_units.values():
        validate_unit_name(unit)
        if use_sudo and not unit.startswith("sovworks-"): raise ValueError(f"sovworks- prefix required with sudo: {unit!r}")

    def _systemctl(action: str, unit: str) -> subprocess.CompletedProcess:
        cmd = ["sudo", "-n", "systemctl", action, unit] if use_sudo else ["systemctl"] + (["--user"] if user_scope else []) + [action, unit]
        return runner(cmd, capture_output=True, text=True, timeout=restart_timeout_s)

    def _deploy(env: str, sha: str) -> dict[str, Any]:
        if env not in env_dirs or env not in env_units:
            raise ValueError(f"unknown deploy environment: {env!r}")
        base = Path(env_dirs[env]).resolve()
        current_link = base / "current"
        had_symlink = current_link.is_symlink()
        prev_raw = os.readlink(current_link) if had_symlink else None
        prev_valid_dir = bool(had_symlink and current_link.exists() and current_link.is_dir())
        target = atomic_symlink_swap(base, sha)
        unit = validate_unit_name(env_units[env])

        def _stop_unit() -> str:
            try:
                st = _systemctl("stop", unit)
                return "service stopped" if st.returncode == 0 else f"service stop rc={st.returncode}"
            except (subprocess.TimeoutExpired, OSError) as st_exc:
                return f"service stop error={st_exc}"

        def _recover_prior_state() -> str:
            if prev_raw is None:
                if current_link.is_symlink():
                    current_link.unlink()
                return f"absent symlink removed; {_stop_unit()}"
            _atomic_link_raw(base, prev_raw)
            if not prev_valid_dir:
                return f"prior dangling symlink restored; {_stop_unit()}"
            try:
                _systemctl("reset-failed", unit)
            except (subprocess.TimeoutExpired, OSError):
                pass
            try:
                rec = _systemctl("restart", unit)
                if rec.returncode == 0:
                    return "prior symlink restored and previous service restarted"
                return f"prior symlink restored; recovery restart rc={rec.returncode}"
            except (subprocess.TimeoutExpired, OSError) as rec_exc:
                return f"prior symlink restored; recovery restart error={rec_exc}"

        try:
            proc = _systemctl("restart", unit)
        except (subprocess.TimeoutExpired, OSError) as exc:
            note = _recover_prior_state()
            raise RuntimeError(f"systemctl restart {unit} failed/timed out ({exc}); {note}") from exc
        if proc.returncode != 0:
            note = _recover_prior_state()
            raise RuntimeError(f"systemctl restart {unit} exited {proc.returncode} ({proc.stderr.strip()}); {note}")
        return {"env": env, "sha": sha, "target": str(target), "unit": unit}

    return _deploy


def make_http_health_proof(
    env_urls: dict[str, str],
    *,
    expected_service: str | None = None,
    sha_field: str | None = None,
    retries: int = 12,
    delay_s: float = 0.25,
    timeout_s: float = 3.0,
):
    """Build a proof_fn(env, sha) polling GET <url> and validating ok==True (and optional sha_field)."""
    def _proof(env: str, sha: str) -> tuple[bool, str]:
        if env not in env_urls:
            return False, f"unknown proof environment: {env!r}"
        url = env_urls[env]
        last_err = "no attempts"
        for attempt in range(max(1, retries)):
            try:
                with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if resp.status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
                    last_err = f"unhealthy status={resp.status} body={str(body)[:200]}"
                elif expected_service and body.get("service") != expected_service:
                    last_err = f"unexpected service={body.get('service')!r}"
                elif sha_field and body.get(sha_field) != sha:
                    last_err = f"{sha_field}={body.get(sha_field)!r} != expected {sha!r}"
                else:
                    return True, f"HTTP 200 ok ({url})"
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < retries:
                time.sleep(delay_s)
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
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps({**payload, "ts": now.isoformat(), "epoch_s": int(now.timestamp())}, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


def pull_deploy_once(repo_url: str, ref: str, base_dir: Path, unit: str, health_url: str, *, use_sudo: bool = True, user_scope: bool = False, heartbeat_path: Path | None = None, min_free_mb: int = 256, git_timeout_s: int = 45, sync_timeout_s: int = 180, runner=subprocess.run, proof_fn=None) -> dict[str, Any]:
    validate_unit_name(unit)
    if use_sudo and not unit.startswith("sovworks-"): raise ValueError(f"sovworks- prefix required with sudo: {unit!r}")
    base = Path(base_dir)
    proof = proof_fn or make_http_health_proof({"live": health_url}, sha_field="git_sha")
    _hb = lambda status, sha="": write_heartbeat(heartbeat_path, {"status": status, "sha": sha, "unit": unit}) if heartbeat_path is not None else None
    def _checked(cmd: list[str], timeout: int, **kw: Any) -> Any:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, **kw)
        if proc.returncode != 0: raise RuntimeError(f"command failed rc={proc.returncode}: {' '.join(cmd)} {getattr(proc, 'stderr', '')}")
        return proc
    def _systemctl(action: str) -> Any:
        cmd = ["sudo", "-n", "systemctl", action, unit] if use_sudo else ["systemctl"] + (["--user"] if user_scope else []) + [action, unit]
        return runner(cmd, capture_output=True, text=True, timeout=30)
    ok_disk, disk_detail = check_disk_headroom((base, Path("/tmp")), min_free_mb)
    if not ok_disk:
        _hb("disk_low")
        raise RuntimeError(disk_detail)
    if not (not repo_url.startswith("-") and not ref.startswith("-")): raise ValueError("unsafe repo_url or ref refused")
    ls = _checked(["git", "ls-remote", "--exit-code", "--", repo_url, ref], git_timeout_s)
    sha = ((ls.stdout or "").split() or [""])[0].lower()
    if not HEX_SHA_RE.fullmatch(sha): raise ValueError(f"unresolved non-hex ref {ref!r}: {sha!r}")
    current = base / "current"
    prev_raw = os.readlink(current) if current.is_symlink() else None
    if current.is_symlink() and Path(current.resolve()).name == sha:
        up_ok, _up_detail = proof("live", sha)
        if up_ok:
            _hb("up_to_date", sha)
            return {"ok": True, "changed": False, "sha": sha}
    rel_dir = base / "releases" / sha
    if not rel_dir.is_dir():
        rel_dir.parent.mkdir(parents=True, exist_ok=True)
        stage = base / "releases" / f".stage-{sha}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        try:
            _checked(["git", "clone", "--depth", "1", "--", repo_url, str(stage)], git_timeout_s)
            _checked(["git", "-C", str(stage), "fetch", "--depth", "1", "origin", sha], git_timeout_s)
            _checked(["git", "-C", str(stage), "checkout", "--detach", sha], git_timeout_s)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        os.replace(stage, rel_dir)
        try:
            _checked(["uv", "sync", "--frozen"], sync_timeout_s, cwd=str(rel_dir))
        except Exception:
            shutil.rmtree(rel_dir, ignore_errors=True)
            raise
    deployer = make_systemd_deployer({"live": base}, {"live": unit}, user_scope=user_scope, use_sudo=use_sudo, runner=runner)
    deployer("live", sha)
    ok, detail = proof("live", sha)
    if not ok:
        rolled_back = False
        try:
            if prev_raw is not None:
                deployer("live", Path(prev_raw).name)
                rolled_back = True
            else:
                if current.is_symlink():
                    current.unlink()
                stop_proc = _systemctl("stop")
                rolled_back = (stop_proc.returncode == 0)
        except Exception:
            pass
        _hb("rolled_back" if rolled_back else "rollback_failed", sha)
        return {"ok": False, "changed": True, "rolled_back": rolled_back, "sha": sha, "detail": detail}
    _hb("deployed", sha)
    return {"ok": True, "changed": True, "rolled_back": False, "sha": sha, "detail": detail}


def verify_live_proof(health_url: str, expected_sha: str, *, heartbeat_path: Path | None = None, max_heartbeat_age_s: int = 600, check_paths: tuple[Path, ...] = (), min_free_mb: int = 256, proof_fn=None) -> tuple[bool, str]:
    ok, detail = (proof_fn or make_http_health_proof({"live": health_url}, sha_field="git_sha"))("live", expected_sha)
    if not ok: return False, detail
    if heartbeat_path is not None:
        hb = Path(heartbeat_path)
        if not hb.is_file(): return False, f"heartbeat missing: {hb}"
        try:
            data = json.loads(hb.read_text(encoding="utf-8"))
            stamp = float(data["epoch_s"]) if isinstance(data, dict) and "epoch_s" in data else hb.stat().st_mtime
        except (OSError, ValueError, TypeError) as exc: return False, f"heartbeat unreadable: {exc}"
        if max(time.time() - stamp, time.time() - hb.stat().st_mtime) > max_heartbeat_age_s: return False, f"heartbeat stale: > {max_heartbeat_age_s}s old"
    disk_ok, disk_detail = check_disk_headroom(check_paths, min_free_mb) if check_paths else (True, "")
    return (True, detail) if disk_ok else (False, disk_detail)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pull deploy and live proof")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pull = sub.add_parser("pull")
    for name in ("--repo-url", "--ref", "--base-dir", "--unit", "--health-url"): pull.add_argument(name, required=True)
    pull.add_argument("--heartbeat-path")
    pull.add_argument("--min-free-mb", type=int, default=256)
    pull.add_argument("--no-sudo", dest="use_sudo", action="store_false", default=True)
    verify = sub.add_parser("verify-live")
    for name in ("--health-url", "--expected-sha"): verify.add_argument(name, required=True)
    verify.add_argument("--heartbeat-path")
    verify.add_argument("--max-heartbeat-age-s", type=int, default=600)
    verify.add_argument("--check-path", action="append", default=[])
    args = ap.parse_args(argv)
    hb = Path(args.heartbeat_path) if args.heartbeat_path else None
    if args.cmd == "pull":
        try:
            result = pull_deploy_once(args.repo_url, args.ref, Path(args.base_dir), args.unit, args.health_url, use_sudo=args.use_sudo, heartbeat_path=hb, min_free_mb=args.min_free_mb)
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"pull failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0 if result.get("ok") else 1
    ok, detail = verify_live_proof(args.health_url, args.expected_sha, heartbeat_path=hb, max_heartbeat_age_s=args.max_heartbeat_age_s, check_paths=tuple(Path(p) for p in args.check_path))
    print(detail)
    return 0 if ok else 1


if __name__ == "__main__": sys.exit(main())
