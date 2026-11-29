"""Separate CD release pipeline on durable_flow: UAT -> proof_of_life -> risk-tiered Prod + verified auto-rollback."""
from __future__ import annotations

from typing import Any, Callable

from sov_factory import durable_flow

DeployFn = Callable[[str, str], dict[str, Any]]
ProofFn = Callable[[str, str], tuple[bool, str]]


class RollbackFailedError(RuntimeError):
    """Raised when Prod proof fails AND rollback deploy or rollback verification also fails."""


def _safe_proof(proof_fn: ProofFn, env: str, sha: str) -> tuple[bool, str]:
    try:
        ok, detail = proof_fn(env, sha)
        return bool(ok), str(detail)
    except Exception as exc:
        return False, f"proof exception ({type(exc).__name__}): {exc}"


def build_release_steps(
    deploy_fn: DeployFn,
    proof_fn: ProofFn,
    *,
    risk_tier: str = "medium",
) -> list[durable_flow.StepSpec]:
    """Build durable CD steps: UAT deploy + proof -> risk-tiered Prod deploy + proof + verified auto-rollback."""
    if risk_tier not in ("low", "medium", "high"):
        raise ValueError(f"unsupported risk_tier: {risk_tier!r}")

    def _deploy_uat(state: dict[str, Any]) -> dict[str, Any]:
        res = deploy_fn("uat", state["target_sha"])
        return {**state, "uat_deployed": True, "uat_deploy_info": res}

    def _verify_uat(state: dict[str, Any]) -> dict[str, Any]:
        ok, detail = _safe_proof(proof_fn, "uat", state["target_sha"])
        if not ok:
            raise RuntimeError(f"UAT proof_of_life failed: {detail}")
        return {**state, "uat_proof_ok": True, "uat_proof_detail": detail}

    def _promote_prod(state: dict[str, Any]) -> dict[str, Any]:
        if not state.get("uat_proof_ok"):
            raise RuntimeError("refusing prod deploy without passing UAT proof_of_life")
        target = state["target_sha"]
        previous = state["previous_prod_sha"]
        deploy_info = deploy_fn("prod", target)
        ok, detail = _safe_proof(proof_fn, "prod", target)
        if not ok:
            try:
                rb_info = deploy_fn("prod", previous)
            except Exception as rb_exc:
                raise RollbackFailedError(
                    f"prod proof failed ({detail}) and rollback deploy to {previous} crashed: {rb_exc}"
                ) from rb_exc
            rb_ok, rb_detail = _safe_proof(proof_fn, "prod", previous)
            if not rb_ok:
                raise RollbackFailedError(
                    f"prod proof failed ({detail}) and rollback verification to {previous} failed: {rb_detail}"
                )
            return {
                **state,
                "prod_deployed": False,
                "rolled_back": True,
                "rollback_verified": True,
                "active_prod_sha": previous,
                "prod_proof_detail": detail,
                "rollback_info": rb_info,
                "rollback_proof_detail": rb_detail,
            }
        return {
            **state,
            "prod_deployed": True,
            "rolled_back": False,
            "rollback_verified": False,
            "active_prod_sha": target,
            "prod_deploy_info": deploy_info,
            "prod_proof_ok": True,
            "prod_proof_detail": detail,
        }

    return [
        durable_flow.StepSpec("deploy_uat", _deploy_uat),
        durable_flow.StepSpec("verify_uat_proof_of_life", _verify_uat),
        durable_flow.StepSpec(
            "promote_prod",
            _promote_prod,
            requires_approval=(risk_tier in ("medium", "high")),
        ),
    ]
