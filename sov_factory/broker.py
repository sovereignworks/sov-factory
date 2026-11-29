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
    "local-vlm": "local",
    "local-llm": "local",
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
        ("muse", "muse-sub", "muse-wonder-full-1.0"),
        ("grok-build", "xai-sub", "grok-4.7"),
        ("agy", "google-sub", "gemini-4-neon-high"),
        ("claude-code", "anthropic-sub", "claude-opus-4-7"),
    ],
    "code": [
        ("cursor-agent", "cursor-sub", "composer-2.5"),
        ("grok-build", "xai-sub", "grok-4.7"),
        ("muse", "muse-sub", "muse-wonder-1.0"),
        ("codex", "openai-sub", "gpt-6-astra"),
    ],
    "grunt": [
        ("grok-build", "xai-sub", "grok-4.7"),
        ("cursor-agent", "cursor-sub", "composer-2.5"),
        ("muse", "muse-sub", "muse-wonder-1.0"),
    ],
}

BUCKETS = {
    "coding": [
        ("muse", "muse-sub", "muse-wonder-1.0"),
        ("opencode", "opencode-free", "opencode/deepseek-v4.1-flash-free"),
        ("cursor-agent", "cursor-sub", "composer-2.5"),
        ("codex", "openai-sub", "gpt-6-astra"),
        ("codex", "openai-sub", "gpt-6.1-sol"),
    ],
    "review": [
        ("codex", "openai-sub", "gpt-6-astra"),
        ("muse", "muse-sub", "muse-wonder-full-1.0"),
        ("codex", "openai-sub", "gpt-6.1-sol"),
    ],
    "judgment": [
        ("claude-code", "anthropic-sub", "claude-opus-4-7"),
        ("agy", "google-sub", "gemini-4-neon-high"),
        ("codex", "openai-sub", "gpt-6.1-sol"),
        ("muse", "muse-sub", "muse-wonder-full-1.0"),
    ],
    "local": [
        ("local-vlm", "local", "local_qwen3_vl_32b"),
        ("local-llm", "local", "local_qwen3_30b_a3b"),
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


_VALID_FAMILIES = frozenset(FAMILY_BY_CLIENT.values())


def _resolve_hour(utc_hour: int | None) -> int:
    if utc_hour is None:
        return time.gmtime().tm_hour
    if type(utc_hour) is not int or not 0 <= utc_hour <= 23:
        raise BrokerError(f"invalid utc_hour: {utc_hour!r}")
    return utc_hour


def _validate_exclude_family(exclude_family: str | None) -> str | None:
    if exclude_family is None:
        return None
    if not isinstance(exclude_family, str) or exclude_family not in _VALID_FAMILIES:
        raise BrokerError(f"invalid exclude_family: {exclude_family!r}")
    return exclude_family


def _validate_quiet_windows(quiet_windows_utc: dict[str, tuple[int, int]] | None) -> dict[str, tuple[int, int]]:
    windows = {"agy": (6, 11)} if quiet_windows_utc is None else quiet_windows_utc
    if not isinstance(windows, dict):
        raise BrokerError("quiet_windows_utc must be a dict")
    validated: dict[str, tuple[int, int]] = {}
    for client, bounds in windows.items():
        if not isinstance(client, str) or not client:
            raise BrokerError(f"invalid quiet window client: {client!r}")
        if not isinstance(bounds, (tuple, list)) or len(bounds) != 2:
            raise BrokerError(f"invalid quiet window for {client!r}: {bounds!r}")
        start_h, end_h = bounds
        if type(start_h) is not int or type(end_h) is not int or not (0 <= start_h <= 23 and 0 <= end_h <= 23):
            raise BrokerError(f"invalid quiet window hours for {client!r}: {bounds!r}")
        validated[client] = (start_h, end_h)
    return validated


def _extract_at_limit_services(capacity: dict | None) -> set[str]:
    if capacity is None:
        return set()
    if not isinstance(capacity, dict):
        raise BrokerError("capacity must be a dict")
    usage = capacity.get("usage", [])
    if not isinstance(usage, list):
        raise BrokerError("capacity.usage must be a list")
    at_limit: set[str] = set()
    for row in usage:
        if not isinstance(row, dict):
            raise BrokerError("capacity.usage rows must be dicts")
        flag = row.get("at_limit", False)
        if type(flag) is not bool:
            raise BrokerError(f"invalid capacity at_limit flag: {flag!r}")
        svc = row.get("service")
        if svc is not None and not isinstance(svc, str):
            raise BrokerError(f"invalid capacity service: {svc!r}")
        if flag and svc:
            at_limit.add(svc)
    return at_limit


def _select_lane(
    lanes: list[tuple[str, str, str]],
    *,
    label: str,
    capacity: dict | None = None,
    exclude_family: str | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> tuple[str, str, str]:
    at_limit_services = _extract_at_limit_services(capacity)
    excluded = _validate_exclude_family(exclude_family)
    hour = _resolve_hour(utc_hour)
    windows = _validate_quiet_windows(quiet_windows_utc)
    for client, service, model in lanes:
        if excluded is not None and family_of(client) == excluded:
            continue
        if service in at_limit_services:
            continue
        if client in windows:
            start_h, end_h = windows[client]
            quiet = start_h <= hour < end_h if start_h <= end_h else hour >= start_h or hour < end_h
            if quiet:
                continue
        return (client, service, model)
    raise BrokerError(f"no available lane for {label} exclude_family={excluded!r}")


def pick_best_lane(
    role: str,
    capacity: dict | None = None,
    exclude_family: str | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> tuple[str, str, str]:
    """Pick the highest-priority available lane, skipping at_limit services or configured quiet windows."""
    return _select_lane(
        ROLE_PREFERENCE.get(role, DEFAULT_LANES),
        label=f"role={role!r}",
        capacity=capacity,
        exclude_family=exclude_family,
        utc_hour=utc_hour,
        quiet_windows_utc=quiet_windows_utc,
    )


def pick_bucket_lane(
    bucket: str,
    *,
    rotation_index: int = 0,
    capacity: dict | None = None,
    exclude_family: str | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> tuple[str, str, str]:
    if not isinstance(bucket, str) or bucket not in BUCKETS:
        raise BrokerError(f"unknown bucket: {bucket!r}")
    if type(rotation_index) is not int or rotation_index < 0:
        raise BrokerError(f"invalid rotation_index: {rotation_index!r}")
    lanes = BUCKETS[bucket]
    offset = rotation_index % len(lanes)
    return _select_lane(
        lanes[offset:] + lanes[:offset],
        label=f"bucket={bucket!r}",
        capacity=capacity,
        exclude_family=exclude_family,
        utc_hour=utc_hour,
        quiet_windows_utc=quiet_windows_utc,
    )


def _eligible_lanes(
    lanes: list[tuple[str, str, str]],
    *,
    capacity: dict | None = None,
    exclude_family: str | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> list[tuple[str, str, str]]:
    at_limit_services = _extract_at_limit_services(capacity)
    excluded = _validate_exclude_family(exclude_family)
    hour = _resolve_hour(utc_hour)
    windows = _validate_quiet_windows(quiet_windows_utc)
    out: list[tuple[str, str, str]] = []
    for client, service, model in lanes:
        if excluded is not None and family_of(client) == excluded:
            continue
        if service in at_limit_services:
            continue
        if client in windows:
            start_h, end_h = windows[client]
            quiet = start_h <= hour < end_h if start_h <= end_h else hour >= start_h or hour < end_h
            if quiet:
                continue
        out.append((client, service, model))
    return out


def pick_author_and_reviewer(
    *,
    rotation_index: int = 0,
    capacity: dict | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> tuple[tuple[str, str, str], tuple[str, str, str]]:
    if type(rotation_index) is not int or rotation_index < 0:
        raise BrokerError(f"invalid rotation_index: {rotation_index!r}")
    coding = BUCKETS["coding"]
    c_off = rotation_index % len(coding)
    authors = _eligible_lanes(
        coding[c_off:] + coding[:c_off],
        capacity=capacity,
        utc_hour=utc_hour,
        quiet_windows_utc=quiet_windows_utc,
    )
    review = BUCKETS["review"]
    r_off = rotation_index % len(review)
    reviewers = _eligible_lanes(
        review[r_off:] + review[:r_off],
        capacity=capacity,
        utc_hour=utc_hour,
        quiet_windows_utc=quiet_windows_utc,
    )
    for author in authors:
        af = family_of(author[0])
        for reviewer in reviewers:
            if family_of(reviewer[0]) != af:
                ensure_different_family(author[0], reviewer[0])
                return (author, reviewer)
    raise BrokerError("no cross-family author/reviewer pair available")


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
