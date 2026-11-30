"""Quote, SKU line and ramp models."""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class OperationType(StrEnum):
    NEW = "new"
    UPGRADE = "upgrade"
    RENEWAL = "renewal"
    ADD_ON = "add_on"
    USER_INCREASE = "user_increase"
    SUPERSEDE = "supersede"


class DealCategory(StrEnum):
    FAST_TRACK = "fast_track"
    ELEVATED = "elevated"
    STANDARD = "standard"


class SkuRamp(BaseModel):
    year: int
    quantity: int
    discount: float  # percentage
    net_price: float
    total_value: float


class QuoteLine(BaseModel):
    sku_id: str
    sku_name: str
    operation_type: OperationType = OperationType.RENEWAL
    quantity: int
    list_price: float
    discount: float
    net_price: float
    ramps: list[SkuRamp] = Field(default_factory=list)
    entitlement_id: str | None = None
    validation_errors: list[str] = Field(default_factory=list)


class RenewalQuote(BaseModel):
    quote_id: str | None = None
    opportunity_id: str
    is_primary: bool = True
    domain: str
    off_domain_email: str | None = None
    operation_type: OperationType = OperationType.RENEWAL
    start_date: date | None = None
    end_date: date | None = None
    term_months: int = 12
    billing_frequency: str = "annual"
    legal_entity_id: str | None = None
    legal_entity_name: str | None = None
    billing_account_id: str | None = None
    contact_id: str | None = None
    channel: str = "direct"
    partner_id: str | None = None
    partner_margin: float | None = None
    product_family: str = "Google Workspace"
    promotion_type: str | None = None
    lines: list[QuoteLine] = Field(default_factory=list)
    total_value: float = 0.0
    approval_reason: str | None = None
    deal_category: DealCategory = DealCategory.STANDARD
    validation_issues: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
