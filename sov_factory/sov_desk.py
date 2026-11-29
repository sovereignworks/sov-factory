"""Room-1 Idea & Strategy Desk: 3-tier promotion firewall with authenticated human authority.

Tier 1 (conversations): raw Q&A and brainstorming — ZERO authority, never creates rules or triggers builds.
Tier 2 (proposals): curated draft Stories, Knowledge Packs, or Skills — status='proposed', still ZERO authority.
Tier 3 (active): ONLY an authenticated HumanAuthority (HMAC-signed token + allowlisted human) may promote or retire.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

VALID_KINDS = frozenset({"story", "skill", "knowledge_pack", "rule"})


class DeskPolicyError(RuntimeError):
    """Raised when an operation violates the 3-tier authenticated human-promotion firewall."""


class HumanAuthority:
    """Trusted HMAC-authenticated human authorization boundary (never exposed to untrusted agents)."""

    def __init__(self, secret: str, allowed_humans: set[str] | frozenset[str]):
        if not secret or len(secret) < 16:
            raise DeskPolicyError("HumanAuthority secret must be at least 16 characters")
        cleaned = frozenset(h.strip() for h in allowed_humans if h and h.strip())
        if not cleaned:
            raise DeskPolicyError("HumanAuthority requires at least one allowed human identity")
        self._secret = secret.encode("utf-8")
        self.allowed_humans = cleaned

    def sign(self, action: str, proposal_id: str, actor: str) -> str:
        if actor not in self.allowed_humans:
            raise DeskPolicyError(f"actor {actor!r} is not an authorized human maintainer")
        msg = f"{action}:{proposal_id}:{actor}".encode("utf-8")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def verify(self, action: str, proposal_id: str, actor: str, auth_token: str) -> None:
        if actor not in self.allowed_humans:
            raise DeskPolicyError(f"unauthorized actor refused: {actor!r}")
        if not isinstance(auth_token, str) or not auth_token:
            raise DeskPolicyError("missing human auth_token")
        expected = self.sign(action, proposal_id, actor)
        if not hmac.compare_digest(expected, auth_token):
            raise DeskPolicyError(f"invalid human auth_token for {action} on {proposal_id}")


class SovDesk:
    """Zero-execution-power brainstorming and curated promotion store (SQLite WAL)."""

    def __init__(self, db_path: Path | str, authority: HumanAuthority):
        self.db_path = Path(db_path)
        self.authority = authority
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _conn(self, immediate: bool = False):
        c = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield c
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    def _init_schema(self) -> None:
        with self._conn(immediate=True) as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS conversations ("
                "entry_id TEXT PRIMARY KEY, topic TEXT NOT NULL, speaker TEXT NOT NULL, "
                "body TEXT NOT NULL, authority TEXT NOT NULL DEFAULT 'none', created_at REAL NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS proposals ("
                "proposal_id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, "
                "body TEXT NOT NULL, source_entry_ids TEXT NOT NULL, status TEXT NOT NULL, "
                "proposed_by TEXT NOT NULL, confirmed_by TEXT, retired_by TEXT, "
                "retire_reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)"
            )

    def record_conversation(self, topic: str, speaker: str, body: str) -> dict[str, Any]:
        """Tier 1: record brainstorming/questions with strictly zero runtime authority."""
        eid = f"conv-{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._conn(immediate=True) as c:
            c.execute(
                "INSERT INTO conversations(entry_id, topic, speaker, body, authority, created_at) "
                "VALUES (?, ?, ?, ?, 'none', ?)",
                (eid, topic.strip(), speaker.strip(), body, now),
            )
        return {"entry_id": eid, "topic": topic.strip(), "speaker": speaker.strip(), "authority": "none"}

    def list_conversations(self, topic: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as c:
            if topic:
                rows = c.execute(
                    "SELECT * FROM conversations WHERE topic=? ORDER BY created_at ASC LIMIT ?",
                    (topic, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM conversations ORDER BY created_at ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def propose(
        self,
        kind: str,
        title: str,
        body: str,
        *,
        proposed_by: str,
        source_entry_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Tier 2: create a draft proposal (Story/Skill/Knowledge Pack/Rule) with zero active authority."""
        if kind not in VALID_KINDS:
            raise DeskPolicyError(f"unsupported proposal kind {kind!r}; expected one of {sorted(VALID_KINDS)}")
        if not title.strip() or not body.strip():
            raise DeskPolicyError("proposal title and body must be non-empty")
        pid = f"prop-{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._conn(immediate=True) as c:
            c.execute(
                "INSERT INTO proposals(proposal_id, kind, title, body, source_entry_ids, status, "
                "proposed_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'proposed', ?, ?, ?)",
                (pid, kind, title.strip(), body, json.dumps(source_entry_ids or []), proposed_by.strip(), now, now),
            )
        return {"proposal_id": pid, "kind": kind, "title": title.strip(), "status": "proposed"}

    def promote(self, proposal_id: str, *, confirmed_by: str, auth_token: str) -> dict[str, Any]:
        """Tier 3: atomically promote a proposed draft to active (authenticated human gate only)."""
        who = confirmed_by.strip()
        self.authority.verify("promote", proposal_id, who, auth_token)
        now = time.time()
        with self._conn(immediate=True) as c:
            cur = c.execute(
                "UPDATE proposals SET status='active', confirmed_by=?, updated_at=? "
                "WHERE proposal_id=? AND status='proposed'",
                (who, now, proposal_id),
            )
            if cur.rowcount != 1:
                raise DeskPolicyError(f"cannot promote {proposal_id!r}: missing or not in status='proposed'")
        return {"proposal_id": proposal_id, "status": "active", "confirmed_by": who}

    def retire(self, proposal_id: str, *, retired_by: str, auth_token: str, reason: str) -> dict[str, Any]:
        """Atomically retire any non-retired proposal (authenticated human gate only)."""
        who = retired_by.strip()
        if not reason.strip():
            raise DeskPolicyError("retire reason is required")
        self.authority.verify("retire", proposal_id, who, auth_token)
        now = time.time()
        with self._conn(immediate=True) as c:
            cur = c.execute(
                "UPDATE proposals SET status='retired', retired_by=?, retire_reason=?, updated_at=? "
                "WHERE proposal_id=? AND status IN ('proposed', 'active')",
                (who, reason.strip(), now, proposal_id),
            )
            if cur.rowcount != 1:
                raise DeskPolicyError(f"cannot retire {proposal_id!r}: missing or already retired")
        return {"proposal_id": proposal_id, "status": "retired", "retired_by": who}

    def list_active(self, kind: str | None = None) -> list[dict[str, Any]]:
        """Return ONLY explicitly human-promoted Tier-3 active items (never raw conversations or drafts)."""
        with self._conn() as c:
            if kind:
                rows = c.execute(
                    "SELECT * FROM proposals WHERE status='active' AND kind=? ORDER BY updated_at ASC",
                    (kind,),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM proposals WHERE status='active' ORDER BY updated_at ASC"
                ).fetchall()
        return [dict(r) for r in rows]
