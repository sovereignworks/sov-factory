"""Pre-scheduled multi-sprint circuit-breaker runner."""
from __future__ import annotations

import dataclasses
import inspect
import math
from collections.abc import Callable
from typing import Any

from pathlib import Path

from sov_factory import durable_flow, program_config

_HEALTH_FIELDS = ("critical_alerts", "ratchet_regressed", "unverified_rollback")
_INTERNAL = frozenset({"_op_key", "_pending_sprint_id", "_pending_failed_stories", "_start_rotation_index", "_program_config_sha256"})


@dataclasses.dataclass(frozen=True)
class SprintPlan:
    sprint_id: str
    title: str
    story_ids: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class SprintHealthGate:
    max_failed_stories: int = 0
    max_critical_alerts: int = 0
    allow_ratchet_regression: bool = False
    allow_unverified_rollback: bool = False

    def __post_init__(self) -> None:
        errs = _gate_errors(self)
        if errs:
            raise ValueError(errs[0])


def _health_count(value: object, label: str) -> tuple[int | None, str | None]:
    if type(value) is bool:
        return None, f"invalid {label}: bool"
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None, f"invalid {label}: non-finite float"
        return None, f"invalid {label}: float"
    if type(value) is not int:
        return None, f"invalid {label}: not int"
    if value < 0:
        return None, f"invalid {label}: negative"
    return value, None


def _health_flag(value: object, label: str) -> tuple[bool | None, str | None]:
    if type(value) is not bool:
        return None, f"invalid {label}: not bool"
    return value, None


def _gate_errors(gate: object) -> list[str]:
    if not isinstance(gate, SprintHealthGate):
        return ["invalid gate: not SprintHealthGate"]
    errors: list[str] = []
    for label, value in (
        ("max_failed_stories", gate.max_failed_stories),
        ("max_critical_alerts", gate.max_critical_alerts),
    ):
        if type(value) is bool:
            errors.append(f"invalid {label}: bool")
        elif type(value) is not int or value < 0:
            errors.append(f"invalid {label}")
    for label, value in (
        ("allow_ratchet_regression", gate.allow_ratchet_regression),
        ("allow_unverified_rollback", gate.allow_unverified_rollback),
    ):
        if type(value) is not bool:
            errors.append(f"invalid {label}: not bool")
    return errors


def _validate_sprints(sprints: list[SprintPlan]) -> None:
    seen: set[str] = set()
    for sprint in sprints:
        if sprint.sprint_id in seen:
            raise ValueError(f"duplicate sprint_id: {sprint.sprint_id}")
        seen.add(sprint.sprint_id)
        stories: set[str] = set()
        for story_id in sprint.story_ids:
            if story_id in stories:
                raise ValueError(f"duplicate story_id {story_id} in sprint {sprint.sprint_id}")
            stories.add(story_id)


def _bindable_kwargs(fn: Callable[..., Any], args: tuple[Any, ...], candidates: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
        bound = sig.bind_partial(*args)
    except (TypeError, ValueError):
        return {}
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    out: dict[str, Any] = {}
    for name, val in candidates.items():
        if val is None or name in bound.arguments:
            continue
        param = sig.parameters.get(name)
        if has_var_kw or (
            param is not None
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            out[name] = val
    return out


def _invoke(
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    state: dict[str, Any],
    extra: dict[str, Any] | None = None,
) -> Any:
    candidates: dict[str, Any] = {}
    if state.get("_op_key") is not None:
        candidates["op_key"] = state["_op_key"]
    if extra:
        candidates.update(extra)
    kwargs = _bindable_kwargs(fn, args, candidates)
    return fn(*args, **kwargs) if kwargs else fn(*args)


def evaluate_sprint_health(
    sprint_result: dict,
    health_snapshot: dict,
    gate: SprintHealthGate = SprintHealthGate(),
) -> tuple[bool, list[str]]:
    if not isinstance(sprint_result, dict):
        return False, ["invalid sprint_result: not dict"]
    if not isinstance(health_snapshot, dict):
        return False, ["invalid health_snapshot: not dict"]
    gate_errors = _gate_errors(gate)
    if gate_errors:
        return False, gate_errors
    if "failed_stories" not in sprint_result:
        return False, ["missing failed_stories in sprint_result"]
    failed, err = _health_count(sprint_result["failed_stories"], "failed_stories")
    if err:
        return False, [err]
    for field in _HEALTH_FIELDS:
        if field not in health_snapshot:
            return False, [f"missing {field} in health_snapshot"]
    alerts, err = _health_count(health_snapshot["critical_alerts"], "critical_alerts")
    if err:
        return False, [err]
    ratchet, err = _health_flag(health_snapshot["ratchet_regressed"], "ratchet_regressed")
    if err:
        return False, [err]
    rollback, err = _health_flag(health_snapshot["unverified_rollback"], "unverified_rollback")
    if err:
        return False, [err]
    blockers: list[str] = []
    if failed > gate.max_failed_stories:
        blockers.append("failed_stories exceeds gate")
    if alerts > gate.max_critical_alerts:
        blockers.append("critical_alerts exceeds gate")
    if ratchet and not gate.allow_ratchet_regression:
        blockers.append("ratchet regression not allowed")
    if rollback and not gate.allow_unverified_rollback:
        blockers.append("unverified rollback not allowed")
    return (not blockers, blockers)


def _strip_op_key(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k != "_op_key"}


def _public(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k not in _INTERNAL}


def _health_update(state: dict, sprint: SprintPlan, sprint_index: int, sprint_ids: list[str],
                  sprints: list[SprintPlan], ok: bool, blockers: list[str],
                  sprint_result: dict) -> dict:
    sprint_results = list(state.get("sprint_results", []))
    sprint_results.append(sprint_result)
    completed = list(state.get("completed_sprints", []))
    if not ok:
        return _public({
            **{k: v for k, v in state.items() if k not in _INTERNAL},
            "status": "halted",
            "completed_sprints": completed,
            "halted_after_sprint": sprint.sprint_id,
            "skipped_sprints": sprint_ids[sprint_index + 1 :],
            "blockers": list(blockers),
            "sprint_results": sprint_results,
        })
    completed.append(sprint.sprint_id)
    done = sprint_index == len(sprints) - 1
    return _public({
        **{k: v for k, v in state.items() if k not in _INTERNAL},
        "status": "completed" if done else "running",
        "completed_sprints": completed,
        "halted_after_sprint": None,
        "skipped_sprints": [],
        "blockers": [],
        "sprint_results": sprint_results,
    })


def run_sprint_chain(
    store: durable_flow.DurableStore,
    chain_id: str,
    sprints: list[SprintPlan],
    run_story_fn: Callable[..., Any],
    health_fn: Callable[..., Any],
    gate: SprintHealthGate = SprintHealthGate(),
    *,
    start_rotation_index: int = 0,
    program_root: str | Path | None = None,
) -> dict:
    if isinstance(start_rotation_index, bool) or not isinstance(start_rotation_index, int) or start_rotation_index < 0:
        raise ValueError("start_rotation_index must be a non-negative int")
    loaded_cfg = program_config.load_program_config(program_root) if program_root is not None else None
    gate_errors = _gate_errors(gate)
    if gate_errors:
        raise ValueError("; ".join(gate_errors))
    _validate_sprints(sprints)
    sprint_ids = [s.sprint_id for s in sprints]
    initial_state = {
        "status": "completed" if not sprints else "running",
        "completed_sprints": [],
        "halted_after_sprint": None,
        "skipped_sprints": [],
        "blockers": [],
        "sprint_results": [],
    }
    if start_rotation_index != 0:
        initial_state["_start_rotation_index"] = start_rotation_index
    if loaded_cfg is not None:
        initial_state["_program_config_sha256"] = durable_flow.canonical_digest(dataclasses.asdict(loaded_cfg))

    def make_story_step(sprint: SprintPlan, story_index: int, story_id: str, rotation_index: int):
        def step_fn(state: dict) -> dict:
            if state.get("status") == "halted":
                return _strip_op_key(state)
            failed = 0 if story_index == 0 else int(state.get("_pending_failed_stories", 0))
            try:
                outcome = _invoke(
                    run_story_fn,
                    (sprint.sprint_id, story_id),
                    state,
                    {"rotation_index": rotation_index, "program_config": loaded_cfg},
                )
            except Exception:
                failed += 1
            else:
                if isinstance(outcome, dict) and outcome.get("status") == "failed":
                    failed += 1
            out = _strip_op_key(dict(state))
            out["_pending_sprint_id"] = sprint.sprint_id
            out["_pending_failed_stories"] = failed
            return out

        return durable_flow.StepSpec(name=f"sprint:{sprint.sprint_id}:story:{story_id}", fn=step_fn)

    def make_health_step(sprint: SprintPlan, sprint_index: int):
        def step_fn(state: dict) -> dict:
            if state.get("status") == "halted":
                return _strip_op_key(state)
            failed = int(state.get("_pending_failed_stories", 0)) if state.get("_pending_sprint_id") == sprint.sprint_id else 0
            sprint_result = {"sprint_id": sprint.sprint_id, "failed_stories": failed}
            try:
                snapshot = _invoke(health_fn, (sprint.sprint_id, dict(sprint_result)), state)
            except Exception:
                ok, blockers = False, ["health_fn raised"]
            else:
                ok, blockers = evaluate_sprint_health(sprint_result, snapshot, gate)
            return _strip_op_key(_health_update(
                state, sprint, sprint_index, sprint_ids, sprints, ok, blockers, sprint_result
            ))

        return durable_flow.StepSpec(name=f"sprint:{sprint.sprint_id}:health", fn=step_fn)

    steps: list[durable_flow.StepSpec] = []
    story_cursor = 0
    for i, sprint in enumerate(sprints):
        for j, story_id in enumerate(sprint.story_ids):
            steps.append(make_story_step(sprint, j, story_id, start_rotation_index + story_cursor))
            story_cursor += 1
        steps.append(make_health_step(sprint, i))
    final = store.run_workflow(
        run_id=chain_id,
        workflow_name="sprint-chain",
        resource_key=f"sprint-chain:{chain_id}",
        initial_state=initial_state,
        steps=steps,
    )
    return _public(final)
