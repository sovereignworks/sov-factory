from __future__ import annotations

import inspect
import json
import math
import os
import selectors
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sov_factory import durable_flow, sprint_chain
from sov_factory.sprint_chain import SprintHealthGate, SprintPlan

_ENV_KEYS = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "TMPDIR",
)
_MAX_STDOUT = 2 * 1024 * 1024


class AgileError(RuntimeError):
    """An Agile command failed or returned invalid output."""


def _read_output(child: subprocess.Popen, timeout_s: float) -> bytes:
    deadline = time.monotonic() + timeout_s
    output = bytearray()
    assert child.stdout is not None
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise subprocess.TimeoutExpired(child.args, timeout_s)
            chunk = os.read(
                child.stdout.fileno(), min(65536, _MAX_STDOUT + 1 - len(output)),
            )
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > _MAX_STDOUT:
                raise AgileError("Agile stdout exceeded 2 MiB")
    child.wait(timeout=max(0.0, deadline - time.monotonic()))
    return bytes(output)


class AgileClient:
    def __init__(self, cmd: str | Path, *, timeout_s: float = 15.0):
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be finite and positive")
        self.cmd = str(cmd)
        self.timeout_s = timeout_s

    def call(self, tool: str, args: dict[str, Any]) -> Any:
        """Invoke cmd TOOL JSON_ARGS and decode one JSON response."""
        env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
        try:
            with subprocess.Popen(
                [self.cmd, tool, json.dumps(args, allow_nan=False)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=env, shell=False,
            ) as child:
                try:
                    output = _read_output(child, self.timeout_s)
                finally:
                    if child.poll() is None:
                        child.kill()
                if child.returncode:
                    raise AgileError(
                        f"Agile command exited with code {child.returncode}",
                    )
            return json.loads(output)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise AgileError(f"Agile command failed: {type(exc).__name__}") from exc

    def list_sprints(self, status: str | None = None) -> list[dict[str, Any]]:
        result = self.call("agile_list_sprints", {})
        sprints = result.get("sprints", []) if isinstance(result, dict) else result
        return [
            sprint for sprint in sprints
            if status is None or sprint.get("status") == status
        ]

    def view_sprint(self, sprint_id: str) -> dict[str, Any]:
        return self.call("agile_view_sprint", {"sprint_id": sprint_id})

    def view_story(self, story_id: str) -> dict[str, Any]:
        return self.call("agile_view_story", {"story_id": story_id})

    def set_story_status(self, story_id: str, status: str, reason: str, *,
                         by: str = "sov-factory") -> Any:
        if status.strip().casefold() == "accepted":
            raise ValueError("Product acceptance belongs to the proof sweep")
        return self.call(
            "agile_set_story_status",
            dict(story_id=story_id, status=status, by=by, reason=reason),
        )

    def link_story(self, story_id: str, note: str, *,
                   call_id: str = "sov-factory",
                   candidate_branch: str | None = None,
                   pr_url: str | None = None, sha: str | None = None) -> Any:
        final_note = note
        for label, value in (("PR", pr_url), ("SHA", sha)):
            if value and value not in final_note:
                final_note = "\n".join(
                    part for part in (final_note.rstrip(), f"{label}: {value}")
                    if part
                )
        args = {"story_id": story_id, "call_id": call_id, "note": final_note}
        if candidate_branch is not None:
            args["candidate_branch"] = candidate_branch
        return self.call("agile_link_story", args)


def _identifier(value: Any, key: str) -> str:
    value = value.get(key, value.get("id")) if isinstance(value, dict) else value
    return value.strip() if isinstance(value, str) else ""


def _archived(value: Any) -> bool:
    return isinstance(value, dict) and bool(
        value.get("archived") or value.get("is_archived")
        or value.get("archived_at") or value.get("status") == "archived"
    )


def _story_ids(sprint: dict[str, Any]) -> tuple[str, ...]:
    stories = sprint.get("stories") or []
    archived = {
        _identifier(item, "story_id") for item in stories if _archived(item)
    }
    ordered = {}
    for item in sprint.get("story_ids") or stories:
        story_id = _identifier(item, "story_id")
        if story_id and story_id not in archived and not _archived(item):
            ordered[story_id] = None
    return tuple(ordered)


def load_sprint_plans(
    client: AgileClient, *, sprint_ids: list[str] | None = None,
    statuses: tuple[str, ...] = ("running", "planned"),
) -> list[SprintPlan]:
    requested = sprint_ids is not None
    if sprint_ids is None:
        sprint_ids = [
            _identifier(item, "sprint_id") for status in statuses
            for item in client.list_sprints(status)
        ]
    plans = []
    for sprint_id in dict.fromkeys(sprint_ids):
        if not sprint_id:
            continue
        sprint = client.view_sprint(sprint_id)
        if not requested and sprint.get("status") not in statuses:
            continue
        story_ids = _story_ids(sprint)
        if story_ids:
            title = (
                sprint.get("goal") or sprint.get("title")
                or sprint.get("name") or sprint_id
            )
            plans.append(SprintPlan(sprint_id, title, story_ids))
    return plans


def _kwargs(fn: Callable[..., Any], args: tuple[Any, ...],
            candidates: dict[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(fn)
        bound = signature.bind_partial(*args)
    except (TypeError, ValueError):
        return {}
    extra = any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        for p in signature.parameters.values()
    )
    allowed = (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
    )
    return {
        key: value for key, value in candidates.items()
        if key not in bound.arguments
        and (signature.parameters[key].kind in allowed
             if key in signature.parameters else extra)
    }


def _report(client: AgileClient, story_id: str,
            result: dict[str, Any]) -> dict[str, Any]:
    success = result.get("status") in ("completed", "ok") or (
        result.get("status") is None and result.get("ok") is True
    )
    pr_url = result.get("pr_url")
    sha = (
        result.get("merged_sha") or result.get("merge_commit_sha")
        or result.get("sha")
    )
    note = (
        f"Completed. PR: {pr_url or 'unavailable'}. "
        f"Merged SHA: {sha or 'unavailable'}."
        if success else str(
            result.get("error") or result.get("reason") or "Story failed or blocked"
        )
    )
    if not success:
        result = {**result, "status": "failed"}
    try:
        client.link_story(story_id, note, pr_url=pr_url, sha=sha)
    except Exception as exc:
        success = False
        result = {**result, "status": "failed", "tracking_error": str(exc)}
    try:
        client.set_story_status(story_id, "review" if success else "blocked", note)
    except Exception as exc:
        result = {**result, "status": "failed", "tracking_error": str(exc)}
    return result


def make_agile_story_runner(
    client: AgileClient, inner_run_story: Callable[..., dict[str, Any]],
) -> Callable[..., dict[str, Any]]:
    def run(sprint_id: str, story_id: str, **kwargs: Any) -> dict[str, Any]:
        try:
            story = client.view_story(story_id)
            client.set_story_status(
                story_id, "in_progress", f"Starting sprint {sprint_id}",
            )
            args = (sprint_id, story_id)
            result = inner_run_story(
                *args, **_kwargs(inner_run_story, args, {**kwargs, "story": story}),
            )
            if not isinstance(result, dict):
                raise AgileError("Story runner must return a dict")
        except Exception as exc:
            result = {"status": "failed", "error": str(exc)}
        return _report(client, story_id, result)
    return run


def run_agile_sprints(
    client: AgileClient, *, db_path: Path, run_id: str,
    inner_run_story: Callable[..., dict[str, Any]],
    health_check: Callable[[str], dict[str, Any]],
    sprint_ids: list[str] | None = None, gate: SprintHealthGate | None = None,
    program_root: Path | None = None,
) -> dict[str, Any]:
    plans = load_sprint_plans(client, sprint_ids=sprint_ids)
    if not plans:
        raise ValueError("No nonempty Agile sprints found")
    store = durable_flow.DurableStore(db_path)
    try:
        return sprint_chain.run_sprint_chain(
            store, run_id, plans, make_agile_story_runner(client, inner_run_story),
            lambda sprint_id, _result: health_check(sprint_id),
            gate=gate if gate is not None else SprintHealthGate(),
            program_root=program_root,
        )
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            close()
