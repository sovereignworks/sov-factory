"""Atomic Linux symlink + systemd deploy and HTTP /health proof_of_life adapters for release_flow."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")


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
    runner=subprocess.run,
    restart_timeout_s: int = 30,
):
    """Build a deploy_fn(env, sha) that restores exact prior symlink state & recovers service on restart failure."""
    for unit in env_units.values():
        validate_unit_name(unit)

    def _systemctl(action: str, unit: str) -> subprocess.CompletedProcess:
        cmd = ["systemctl"] + (["--user"] if user_scope else []) + [action, unit]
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
