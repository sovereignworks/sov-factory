#!/usr/bin/env python3
"""DBOS-style durable workflow runtime on Linux (SQLite WAL / drop-in upgradeable to DBOS+Postgres).

Hardened per independent Codex gpt-6-astra review (c_eb688bd9):
- Unique per-execution holder IDs + monotonic fencing generations checked transactionally on every checkpoint write
- Immutable run identity (workflow_name, resource_key, input_json) + input_hash validation on resume
- Unique step-name enforcement before execution
- Content-bound human approvals (tied to exact pending artifact digest; rejects pre-approvals & stale digests)
- Deterministic idempotency keys (run_id + step_name + input_hash) for external broker deduplication across crashes
- Exception-safe lease cleanup (never leaks leases or masks the primary exception) + explicit SQLite connection closing
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class LeaseHeldError(RuntimeError):
    """Raised when another active execution holds the durable lease for a resource key."""


class LeaseFencedError(RuntimeError):
    """Raised when a worker's fencing generation is no longer the active owner of the lease."""


class RunMismatchError(RuntimeError):
    """Raised when resuming a run_id with incompatible workflow, resource_key, or inputs."""


class ApprovalPending(RuntimeError):
    """Raised cleanly when a workflow pauses at a durable human-approval gate."""
    def __init__(self, run_id: str, step_name: str, digest: str, summary: str):
        self.run_id = run_id
        self.step_name = step_name
        self.digest = digest
        self.summary = summary
        super().__init__(f"run {run_id} waiting for approval at {step_name} (digest {digest}): {summary}")


@dataclass(frozen=True)
class StepSpec:
    name: str
    fn: Callable[[dict[str, Any]], dict[str, Any]]
    requires_approval: bool = False


def canonical_digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode("utf-8")).hexdigest()[:16]


class DurableStore:
    """Crash-safe SQLite WAL state store with transactional lease fencing."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS workflow_runs (
                    run_id TEXT PRIMARY KEY,
                    workflow_name TEXT NOT NULL,
                    resource_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    input_json TEXT NOT NULL,
                    output_json TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workflow_steps (
                    run_id TEXT NOT NULL,
                    step_name TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_json TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (run_id, step_name)
                );
                CREATE TABLE IF NOT EXISTS workflow_leases (
                    resource_key TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workflow_approvals (
                    run_id TEXT NOT NULL,
                    step_name TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    note TEXT NOT NULL,
                    approved_at REAL NOT NULL,
                    PRIMARY KEY (run_id, step_name, input_hash)
                );
                CREATE TABLE IF NOT EXISTS escalation_cooldowns (
                    fingerprint TEXT PRIMARY KEY,
                    last_sent_at REAL NOT NULL
                );
            """)

    def acquire_lease(
        self,
        resource_key: str,
        holder: str | None = None,
        ttl_s: int = 1800,
        now: float | None = None,
    ) -> tuple[str, int]:
        """Acquire an exclusive fenced lease. Rejects ANY active overlapping acquisition."""
        exec_holder = holder or f"exec-{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        exp = ts + ttl_s
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT holder, generation, expires_at FROM workflow_leases WHERE resource_key=?",
                (resource_key,),
            ).fetchone()
            if row and row[2] > ts:
                c.execute("ROLLBACK")
                raise LeaseHeldError(f"lease for {resource_key!r} held by {row[0]!r} (gen {row[1]}) until {row[2]:.0f}")
            next_gen = (row[1] + 1) if row else 1
            c.execute(
                "INSERT OR REPLACE INTO workflow_leases (resource_key, holder, generation, expires_at) VALUES (?, ?, ?, ?)",
                (resource_key, exec_holder, next_gen, exp),
            )
            c.execute("COMMIT")
            return exec_holder, next_gen

    def renew_lease(
        self,
        resource_key: str,
        holder: str,
        generation: int,
        ttl_s: int = 1800,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute(
                "UPDATE workflow_leases SET expires_at=? WHERE resource_key=? AND holder=? AND generation=? AND expires_at>?",
                (ts + ttl_s, resource_key, holder, generation, ts),
            )
            if cur.rowcount != 1:
                c.execute("ROLLBACK")
                raise LeaseFencedError(f"lease fenced/expired for {resource_key!r} holder={holder!r} gen={generation}")
            c.execute("COMMIT")

    def release_lease(self, resource_key: str, holder: str, generation: int) -> None:
        with self._conn() as c:
            c.execute(
                "DELETE FROM workflow_leases WHERE resource_key=? AND holder=? AND generation=?",
                (resource_key, holder, generation),
            )

    def _assert_fenced_tx(self, c: sqlite3.Connection, resource_key: str, holder: str, generation: int, now: float) -> None:
        row = c.execute(
            "SELECT holder, generation, expires_at FROM workflow_leases WHERE resource_key=?",
            (resource_key,),
        ).fetchone()
        if not row or row[0] != holder or row[1] != generation or row[2] <= now:
            raise LeaseFencedError(f"lease fenced/expired for {resource_key!r} holder={holder!r} gen={generation}")

    def should_escalate(self, fingerprint: str, cooldown_s: int = 3600, now: float | None = None) -> bool:
        """Return True at most once per cooldown_s window for a given fault fingerprint."""
        ts = time.time() if now is None else now
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT last_sent_at FROM escalation_cooldowns WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
            if row and (ts - row[0]) < cooldown_s:
                c.execute("ROLLBACK")
                return False
            c.execute(
                "INSERT OR REPLACE INTO escalation_cooldowns (fingerprint, last_sent_at) VALUES (?, ?)",
                (fingerprint, ts),
            )
            c.execute("COMMIT")
            return True

    def approve(self, run_id: str, step_name: str, expected_digest: str, approved_by: str, note: str = "") -> None:
        """Bind human approval to the exact pending gate artifact digest (refuses pre-approval or mismatch)."""
        ts = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            pending = c.execute(
                "SELECT input_hash, status FROM workflow_steps WHERE run_id=? AND step_name=?",
                (run_id, step_name),
            ).fetchone()
            if not pending or pending[1] != "waiting_approval":
                c.execute("ROLLBACK")
                raise RunMismatchError(f"no waiting_approval gate for {run_id}/{step_name}")
            if pending[0] != expected_digest:
                c.execute("ROLLBACK")
                raise RunMismatchError(f"approval digest mismatch: pending={pending[0]} != expected={expected_digest}")
            c.execute(
                "INSERT OR REPLACE INTO workflow_approvals (run_id, step_name, input_hash, approved_by, note, approved_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, step_name, expected_digest, approved_by, note, ts),
            )
            c.execute("COMMIT")

    def get_approval(self, run_id: str, step_name: str, input_hash: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT approved_by, note, approved_at, input_hash FROM workflow_approvals "
                "WHERE run_id=? AND step_name=? AND input_hash=?",
                (run_id, step_name, input_hash),
            ).fetchone()
            if not row:
                return None
            return {"approved_by": row[0], "note": row[1], "approved_at": row[2], "digest": row[3]}

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT run_id, workflow_name, resource_key, status, output_json, error FROM workflow_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "run_id": row[0],
                "workflow_name": row[1],
                "resource_key": row[2],
                "status": row[3],
                "output": json.loads(row[4]) if row[4] else None,
                "error": row[5],
            }

    def _claim_run(self, run_id: str, workflow_name: str, resource_key: str, init_json: str, holder: str, gen: int) -> str | None:
        ts = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            self._assert_fenced_tx(c, resource_key, holder, gen, ts)
            existing = c.execute(
                "SELECT workflow_name, resource_key, input_json, status FROM workflow_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            prior_status: str | None = None
            if existing:
                if existing[:3] != (workflow_name, resource_key, init_json):
                    c.execute("ROLLBACK")
                    raise RunMismatchError(f"run_id {run_id!r} already bound to different workflow/resource/input")
                prior_status = existing[3]
                if prior_status != "completed":
                    c.execute("UPDATE workflow_runs SET status='running', updated_at=? WHERE run_id=?", (ts, run_id))
            else:
                c.execute(
                    "INSERT INTO workflow_runs (run_id, workflow_name, resource_key, status, input_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'running', ?, ?, ?)",
                    (run_id, workflow_name, resource_key, init_json, ts, ts),
                )
            c.execute("COMMIT")
            return prior_status

    def _pause_for_approval(self, run_id: str, step_name: str, in_hash: str, resource_key: str, holder: str, gen: int) -> None:
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            self._assert_fenced_tx(c, resource_key, holder, gen, now)
            c.execute(
                "INSERT OR REPLACE INTO workflow_steps (run_id, step_name, input_hash, status, output_json, updated_at) "
                "VALUES (?, ?, ?, 'waiting_approval', NULL, ?)",
                (run_id, step_name, in_hash, now),
            )
            c.execute("UPDATE workflow_runs SET status='waiting_approval', updated_at=? WHERE run_id=?", (now, run_id))
            c.execute("COMMIT")

    def _mark_failed(self, run_id: str, resource_key: str, holder: str, gen: int, exc: Exception) -> None:
        try:
            now = time.time()
            with self._conn() as c:
                c.execute("BEGIN IMMEDIATE")
                self._assert_fenced_tx(c, resource_key, holder, gen, now)
                c.execute(
                    "UPDATE workflow_runs SET status='failed', error=?, updated_at=? WHERE run_id=?",
                    (f"{type(exc).__name__}: {exc}"[:500], now, run_id),
                )
                c.execute("COMMIT")
        except Exception as persist_exc:
            print(f"durable_flow: failed to persist failure status for {run_id}: {persist_exc}", file=sys.stderr)

    def run_workflow(
        self,
        run_id: str,
        workflow_name: str,
        resource_key: str,
        initial_state: dict[str, Any],
        steps: list[StepSpec],
        holder: str | None = None,
        lease_ttl_s: int = 1800,
    ) -> dict[str, Any]:
        """Execute steps durably with fenced checkpoints, immutable run checks, and content-bound approvals."""
        names = [s.name for s in steps]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate step names in workflow {workflow_name!r}: {names}")
        init_json = json.dumps(initial_state, sort_keys=True)
        exec_holder, gen = self.acquire_lease(resource_key, holder=holder, ttl_s=lease_ttl_s)
        run_claimed = False
        prior_status: str | None = None
        try:
            prior_status = self._claim_run(run_id, workflow_name, resource_key, init_json, exec_holder, gen)
            run_claimed = True
            state = dict(initial_state)
            for spec in steps:
                in_hash = canonical_digest(state)
                with self._conn() as c:
                    cached = c.execute(
                        "SELECT status, input_hash, output_json FROM workflow_steps WHERE run_id=? AND step_name=?",
                        (run_id, spec.name),
                    ).fetchone()
                if cached and cached[0] == "completed" and cached[1] != in_hash:
                    raise RunMismatchError(
                        f"checkpoint input_hash drift on {run_id}/{spec.name}: stored={cached[1]} != current={in_hash}"
                    )

                appr = None
                if spec.requires_approval:
                    appr = self.get_approval(run_id, spec.name, in_hash)
                    if appr is None:
                        self._pause_for_approval(run_id, spec.name, in_hash, resource_key, exec_holder, gen)
                        raise ApprovalPending(run_id, spec.name, in_hash, f"awaiting approval before {spec.name}")

                if cached and cached[0] == "completed":
                    state = json.loads(cached[2])
                    continue

                if appr is not None:
                    state = {**state, "approval": appr}

                self.renew_lease(resource_key, exec_holder, gen, ttl_s=lease_ttl_s)
                step_input = {**state, "_op_key": f"{run_id}-{spec.name}-{in_hash}"}
                out = spec.fn(step_input)
                if not isinstance(out, dict):
                    raise TypeError(f"step {spec.name!r} must return dict, got {type(out).__name__}")
                out.pop("_op_key", None)

                now = time.time()
                with self._conn() as c:
                    c.execute("BEGIN IMMEDIATE")
                    self._assert_fenced_tx(c, resource_key, exec_holder, gen, now)
                    c.execute(
                        "INSERT OR REPLACE INTO workflow_steps (run_id, step_name, input_hash, status, output_json, updated_at) "
                        "VALUES (?, ?, ?, 'completed', ?, ?)",
                        (run_id, spec.name, in_hash, json.dumps(out, sort_keys=True), now),
                    )
                    c.execute("COMMIT")
                state = out

            now = time.time()
            with self._conn() as c:
                c.execute("BEGIN IMMEDIATE")
                self._assert_fenced_tx(c, resource_key, exec_holder, gen, now)
                c.execute(
                    "UPDATE workflow_runs SET status='completed', output_json=?, error=NULL, updated_at=? WHERE run_id=?",
                    (json.dumps(state, sort_keys=True), now, run_id),
                )
                c.execute("COMMIT")
            return state
        except ApprovalPending:
            raise
        except RunMismatchError as exc:
            if run_claimed and prior_status != "completed":
                self._mark_failed(run_id, resource_key, exec_holder, gen, exc)
            raise
        except Exception as exc:
            if run_claimed:
                self._mark_failed(run_id, resource_key, exec_holder, gen, exc)
            raise
        finally:
            try:
                self.release_lease(resource_key, exec_holder, gen)
            except Exception as rel_exc:
                print(f"durable_flow: failed to release lease for {resource_key}: {rel_exc}", file=sys.stderr)
