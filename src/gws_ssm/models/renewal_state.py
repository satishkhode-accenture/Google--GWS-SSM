"""Durable state stored in Firestore, one document per renewal case."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from .case import CaseStatus, PriorContractData, RenewalCase
from .quote import RenewalQuote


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
    analyst_pending_items: list[str] = Field(default_factory=list)
    skyvine_request_text: str | None = None
    approval_reason_text: str | None = None
    agreement_draft_id: str | None = None
    booking_order_id: str | None = None
    provisioning_ok: bool | None = None
    audit_trail: list[AuditEntry] = Field(default_factory=list)
    shadow_mode: bool = True
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    def add_audit(self, actor: str, action: str, source_ref: str | None = None, **details: Any) -> None:
        self.audit_trail.append(
            AuditEntry(actor=actor, action=action, source_ref=source_ref, details=details)
        )
        self.updated_at = datetime.utcnow()
