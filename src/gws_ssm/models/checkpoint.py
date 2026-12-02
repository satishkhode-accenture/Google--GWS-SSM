"""Typed human-in-the-loop checkpoints.

A checkpoint is one thing an analyst must do before a case can move on. It carries the data
needed to show a screen for it (``payload``) and records the analyst's answer (``decision``).
"""

from __future__ import annotations

from gws_ssm.clock import utcnow
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class CheckpointType(StrEnum):
    FIELD_REVIEW = "field_review"            # confirm doubtful fields in a document (key = doc_id)
    BASELINE_CONFLICTS = "baseline_conflicts"  # reconcile conflicting source systems
    PRICING_CONFIRM = "pricing_confirm"      # confirm year-by-year pricing with sales
    ENTITY_CHOICE = "entity_choice"          # choose legal entity / contact / billing account
    SKYVINE_PRICING = "skyvine_pricing"      # provide Skyvine-approved SKU pricing
    QUOTE_REVIEW = "quote_review"            # review the quote and submit it in Vector
    AGREEMENT_REVIEW = "agreement_review"    # review/confirm the agreement draft
    CLOSE_OUT = "close_out"                  # post the close-out update, close the Vector case
    TASK = "task"                            # anything without a dedicated screen (also legacy)


class CheckpointStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class Checkpoint(BaseModel):
    id: str = Field(default_factory=_new_id)
    type: CheckpointType
    title: str                      # one-line summary shown in lists and legacy `analyst_pending_items`
    key: str = ""                   # distinguishes several checkpoints of one type (e.g. a doc_id)
    payload: dict[str, Any] = Field(default_factory=dict)   # data the screen needs
    status: CheckpointStatus = CheckpointStatus.OPEN
    created_at: datetime = Field(default_factory=utcnow)
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    decision: dict[str, Any] | None = None

    @property
    def is_open(self) -> bool:
        return self.status == CheckpointStatus.OPEN
