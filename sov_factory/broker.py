"""100% Linux HTTP client and multi-vendor lane selector for flat-rate AI broker routing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.request
from dataclasses import dataclass

LIMITS = {"agy": 150_000}
DEFAULT_LIMIT = 600_000
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,120}$")

FAMILY_BY_CLIENT = {
    "codex": "openai",
    "grok-build": "xai",
    "agy": "google",
    "claude-code": "anthropic",
    "muse": "meta",
    "cursor-agent": "cursor",
    "opencode": "opencode",
}

DEFAULT_LANES = [
    ("codex", "openai-sub", "gpt-6-astra"),
    ("grok-build", "xai-sub", "grok-4.7"),
    ("agy", "google-sub", "gemini-4-neon-high"),
]

# Frontier models plan & review (catching each other's blind spots); high-headroom lanes do grunt work.
ROLE_PREFERENCE = {
    "plan": [
        ("codex", "openai-sub", "gpt-6-astra"),
        ("agy", "google-sub", "gemini-4-neon-high"),
        ("claude-code", "anthropic-sub", "claude-opus-4-7"),
        ("grok-build", "xai-sub", "grok-4.7"),
    ],
    "review": [
        ("codex", "openai-sub", "gpt-6-astra"),
        ("grok-build", "xai-sub", "grok-4.7"),
        ("agy", "google-sub", "gemini-4-neon-high"),
        ("claude-code", "anthropic-sub", "claude-opus-4-7"),
    ],
    "code": [
        ("cursor-agent", "cursor-sub", "composer-2.5"),
        ("grok-build", "xai-sub", "grok-4.7"),
        ("muse", "muse-sub", "muse"),
        ("codex", "openai-sub", "gpt-6-astra"),
    ],
    "grunt": [
        ("grok-build", "xai-sub", "grok-4.7"),
        ("cursor-agent", "cursor-sub", "composer-2.5"),
        ("muse", "muse-sub", "muse"),
    ],
}


class BrokerError(RuntimeError):
    """Raised when a broker call cannot be submitted or fails."""


@dataclass(frozen=True)
class CallResult:
    call_id: str
    client: str
    service: str
    model: str
    state: str
    answer: str
    prompt_sha256: str


def family_of(client: str) -> str:
    if client not in FAMILY_BY_CLIENT:
        raise BrokerError(f"unknown broker client family: {client!r}")
    return FAMILY_BY_CLIENT[client]


def ensure_different_family(author_client: str, reviewer_client: str) -> None:
    if family_of(author_client) == family_of(reviewer_client):
        raise BrokerError(
            f"reviewer {reviewer_client!r} shares vendor family {family_of(author_client)!r} with author {author_client!r}"
        )


def pick_reviewer(author_client: str, candidates=DEFAULT_LANES) -> tuple[str, str, str]:
    af = family_of(author_client)
    for lane in candidates:
        if family_of(lane[0]) != af:
            return lane
    raise BrokerError(f"no different-family reviewer available for {author_client!r}")


def pick_best_lane(
    role: str,
    capacity: dict | None = None,
    exclude_family: str | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> tuple[str, str, str]:
    """Pick the highest-priority available lane, skipping at_limit services or configured quiet windows."""
    at_limit_services = set()
    for row in (capacity or {}).get("usage", []):
        if row.get("at_limit") and row.get("service"):
            at_limit_services.add(row["service"])
    hour = time.gmtime().tm_hour if utc_hour is None else utc_hour
    windows = quiet_windows_utc if quiet_windows_utc is not None else {"agy": (6, 11)}
    for client, service, model in ROLE_PREFERENCE.get(role, DEFAULT_LANES):
        if exclude_family and family_of(client) == exclude_family:
            continue
        if service in at_limit_services:
            continue
        if client in windows:
            start_h, end_h = windows[client]
            if start_h <= hour < end_h:
                continue
        return (client, service, model)
    raise BrokerError(f"no available lane for role={role!r} exclude_family={exclude_family!r}")


def validate_arg(name: str, value: str) -> str:
    if not isinstance(value, str) or not SAFE_TOKEN_RE.fullmatch(value):
        raise BrokerError(f"unsafe {name} refused: {value!r}")
    return value


def validate_prompt(client: str, prompt: str) -> str:
    limit = LIMITS.get(client, DEFAULT_LIMIT)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    if len(prompt) > limit:
        raise BrokerError(f"PROMPT_TOO_LARGE: {len(prompt)} chars > {limit} for {client} (sha256 {digest[:16]})")
    return digest


def _http_json(method: str, url: str, token: str, body=None, timeout: int = 30) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        method=method,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_capacity(broker_url: str | None = None, token: str | None = None) -> dict:
    """Read broker /v1/capacity over HTTP."""
    url = (broker_url or os.environ.get("SOV_AGENT_URL") or "").rstrip("/")
    tok = token or os.environ.get("SOV_AGENT_TOKEN")
    if not url or not tok:
        raise BrokerError("SOV_AGENT_URL and SOV_AGENT_TOKEN are required")
    return _http_json("GET", f"{url}/v1/capacity", tok, timeout=15)


def call(
    client: str,
    service: str,
    model: str,
    prompt: str,
    idempotency_key: str,
    timeout_s: int = 900,
    job_prefix: str = "sov",
    broker_url: str | None = None,
    token: str | None = None,
    poll_interval_s: float = 10.0,
) -> CallResult:
    """Submit and poll a durable idempotent call to an HTTP broker."""
    validate_arg("client", client)
    validate_arg("service", service)
    validate_arg("model", model)
    validate_arg("idempotency_key", idempotency_key)
    digest = validate_prompt(client, prompt)
    url = (broker_url or os.environ.get("SOV_AGENT_URL") or "").rstrip("/")
    tok = token or os.environ.get("SOV_AGENT_TOKEN")
    if not url or not tok:
        raise BrokerError("SOV_AGENT_URL and SOV_AGENT_TOKEN are required")
    req_body = {
        "schema_version": 1,
        "select": {"client": client, "service": service, "model": model},
        "wait_s": 0,
        "deadline_s": int(timeout_s),
        "prompt": prompt,
        "idempotency_key": idempotency_key,
        "effort": "high",
    }
    reply = _http_json("POST", f"{url}/v1/calls", tok, body=req_body, timeout=60)
    cid = reply.get("call_id")
    if not cid:
        raise BrokerError(f"broker submit refused: {json.dumps(reply)[:300]}")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(poll_interval_s)
        d = _http_json("GET", f"{url}/v1/calls/{cid}?wait_s=0", tok, timeout=30)
        st = d.get("state")
        if st in ("done", "failed", "cancelled", "expired"):
            ans = d.get("answer") or (d.get("outcome") or {}).get("answer")
            text = ans if isinstance(ans, str) else json.dumps(ans, indent=1)
            return CallResult(cid, client, service, model, st, text, digest)
    raise BrokerError(f"call {cid} timed out after {timeout_s}s")
