"""Vector case and renewal opportunity models."""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from gws_ssm.clock import utcnow
from pydantic import BaseModel, Field


class CaseStatus(StrEnum):
    NEW = "new"
    RESEARCH = "research"
    PRICING = "pricing"
    OPPORTUNITY_READY = "opportunity_ready"
    SKYVINE_PENDING = "skyvine_pending"
    SKYVINE_APPROVED = "skyvine_approved"
    QUOTE_DRAFT = "quote_draft"
    QUOTE_SUBMITTED = "quote_submitted"
    DEAL_ROOM_PENDING = "deal_room_pending"
    APPROVED = "approved"
    AGREEMENT_DRAFT = "agreement_draft"
    SIGNED = "signed"
    BOOKING = "booking"
    PROVISIONED = "provisioned"
    CLOSED = "closed"
    EXCEPTION = "exception"


class Channel(StrEnum):
    DIRECT = "direct"
    RESELLER = "reseller"
    DISTRIBUTOR = "distributor"


class Document(BaseModel):
    doc_id: str
    doc_type: str  # pricing_sheet | order_form | supporting
    vector_record_id: str | None = None
    ocr_confidence: float | None = None
    extracted_fields: dict[str, Any] = Field(default_factory=dict)
    doubtful_fields: list[str] = Field(default_factory=list)
    uploaded_at: datetime | None = None


class PriorContractData(BaseModel):
    """Merged baseline from Google Admin, Oreo and Cloud Orders Reporting."""

    domain: str
    off_domain_email: str | None = None
    subscription_id: str | None = None
    plan: str | None = None
    channel: Channel | None = None
    contract_start: datetime | None = None
    contract_end: datetime | None = None
    billing_id: str | None = None
    billing_frequency: str | None = None
    partner_margin: float | None = None
    discounts: dict[str, float] = Field(default_factory=dict)  # sku -> discount %
    source_conflicts: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)

    @property
    def term_months(self) -> int:
        """Contract term in months, at least 12. The one rule used for pricing, the quote and Vector.

        ``contract_end`` is the last day of the term (the quote builder sets its own end date to
        start + term − 1 day), so a contract running 2024-01-01 → 2026-12-31 is 36 months. Counting
        the raw month difference would give 35 and drop a whole contract year.
        """
        if self.contract_start and self.contract_end:
            end = self.contract_end + timedelta(days=1)
            months = (end.year - self.contract_start.year) * 12 + end.month - self.contract_start.month
            return max(months, 12)
        return 12


class RenewalCase(BaseModel):
    case_id: str
    vector_case_url: str | None = None
    domain: str
    customer_name: str
    channel: Channel = Channel.DIRECT
    sales_specialist_email: str | None = None
    chat_space_id: str | None = None
    status: CaseStatus = CaseStatus.NEW
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    documents: list[Document] = Field(default_factory=list)
    prior_contract: PriorContractData | None = None
    opportunity_id: str | None = None
    quote_id: str | None = None
    skyvine_request_id: str | None = None
    deal_room_id: str | None = None
    agreement_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
