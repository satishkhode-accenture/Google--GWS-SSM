"""Durable state stored in Firestore, one document per renewal case."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, computed_field, model_validator

from .case import CaseStatus, PriorContractData, RenewalCase
from .checkpoint import Checkpoint, CheckpointStatus, CheckpointType
from .quote import RenewalQuote


class CaseConflictError(Exception):
    """The case was changed by someone else after it was loaded, so this save was refused."""


def check_version(case_id: str, stored: int | None, expected: int) -> None:
    """Optimistic-lock rule used by the state store.

    ``stored`` is the version in the database (``None`` when there is no document yet); ``expected`` is
    the version the caller loaded (0 for a case that has never been saved). Documents written before
    versions existed count as version 0.
    """
    if stored is None:
        if expected != 0:
            raise CaseConflictError(f"Case {case_id} no longer exists")
    elif stored != expected:
        raise CaseConflictError(
            f"Case {case_id} was changed by someone else (saved version {stored}, you loaded {expected})"
        )


def effect_key(*parts: Any) -> str:
    """Name of one external side effect in a case's ledger (safe as a Firestore field name)."""
    return "e_" + re.sub(r"\W", "_", ":".join(str(p) for p in parts))


def merge_effects(mine: dict[str, Any] | None, stored: dict[str, Any] | None) -> dict[str, Any]:
    """The ledger only grows: a save from a copy that missed an entry must not drop it."""
    return {**(mine or {}), **(stored or {})}


class RenewalStage(StrEnum):
    """Coarse workflow stage — drives orchestrator routing."""

    INTAKE = "intake"
    RESEARCH = "research"
    PRICING = "pricing"
    OPPORTUNITY = "opportunity"
    QUOTE = "quote"
    APPROVAL = "approval"
    AGREEMENT = "agreement"
    CLOSE = "close"
    DONE = "done"
    ERROR = "error"


class AuditEntry(BaseModel):
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    actor: str  # agent/service name
    action: str
    source_ref: str | None = None  # source system record id
    details: dict[str, Any] = Field(default_factory=dict)


class RenewalState(BaseModel):
    """Full mutable state for one renewal case; persisted to Firestore."""

    case_id: str
    stage: RenewalStage = RenewalStage.INTAKE
    case: RenewalCase
    prior_contract: PriorContractData | None = None
    quote: RenewalQuote | None = None
    checkpoints: list[Checkpoint] = Field(default_factory=list)
    skyvine_request_text: str | None = None
    approval_reason_text: str | None = None
    agreement_draft_id: str | None = None
    booking_order_id: str | None = None
    provisioning_ok: bool | None = None
    audit_trail: list[AuditEntry] = Field(default_factory=list)
    shadow_mode: bool = True
    # External calls already made (name -> result), so a retry never repeats them. Append-only and
    # written straight to the database the moment a call succeeds, outside the version check.
    effects: dict[str, Any] = Field(default_factory=dict)
    version: int = 0  # bumped by every save; a save from a stale copy is refused (see check_version)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_pending_items(cls, data: Any) -> Any:
        """Accept ``analyst_pending_items`` (list of strings) from older documents/callers.

        It used to be a stored field; it is now derived from the open checkpoints. When a
        document has no ``checkpoints`` yet, its strings become generic ``task`` checkpoints.
        When ``checkpoints`` exist, the key is just the derived copy and is ignored.
        """
        if isinstance(data, dict) and "analyst_pending_items" in data:
            data = dict(data)
            legacy = data.pop("analyst_pending_items") or []
            if not data.get("checkpoints") and legacy:
                data["checkpoints"] = [{"type": CheckpointType.TASK, "title": t} for t in legacy]
        return data

    @computed_field  # type: ignore[prop-decorator]
    @property
    def analyst_pending_items(self) -> list[str]:
        """Titles of open checkpoints. Kept for the Cloud Workflow and older clients."""
        return [c.title for c in self.checkpoints if c.is_open]

    # ── checkpoints ──────────────────────────────────────────────────────────

    def open_checkpoints(self, type: CheckpointType | None = None) -> list[Checkpoint]:
        return [c for c in self.checkpoints if c.is_open and (type is None or c.type == type)]

    def find_checkpoint(self, checkpoint_id: str) -> Checkpoint | None:
        return next((c for c in self.checkpoints if c.id == checkpoint_id), None)

    def add_checkpoint(
        self,
        type: CheckpointType,
        title: str,
        payload: dict[str, Any] | None = None,
        key: str = "",
    ) -> Checkpoint:
        """Open a checkpoint, or return the one already open for the same (type, key).

        The orchestrator re-runs stages repeatedly while waiting on an analyst; de-duplicating
        here stops each run from queueing the same task again.
        """
        existing = next((c for c in self.open_checkpoints(type) if c.key == key), None)
        if existing:
            return existing
        cp = Checkpoint(type=type, title=title, key=key, payload=payload or {})
        self.checkpoints.append(cp)
        self.updated_at = datetime.utcnow()
        return cp

    def resolve_checkpoint(
        self, cp: Checkpoint, by: str = "", decision: dict[str, Any] | None = None
    ) -> None:
        cp.status = CheckpointStatus.RESOLVED
        cp.resolved_at = datetime.utcnow()
        cp.resolved_by = by or None
        cp.decision = decision
        self.updated_at = datetime.utcnow()

    def resolve_all_checkpoints(self, by: str = "") -> int:
        """Bulk-resolve everything open (the legacy ``/advance`` behaviour)."""
        open_ = self.open_checkpoints()
        for cp in open_:
            self.resolve_checkpoint(cp, by)
        return len(open_)

    def has_resolved(self, type: CheckpointType, key: str | None = None) -> bool:
        return any(
            c.status == CheckpointStatus.RESOLVED and c.type == type and (key is None or c.key == key)
            for c in self.checkpoints
        )

    def add_audit(self, actor: str, action: str, source_ref: str | None = None, **details: Any) -> None:
        self.audit_trail.append(
            AuditEntry(actor=actor, action=action, source_ref=source_ref, details=details)
        )
        self.updated_at = datetime.utcnow()
