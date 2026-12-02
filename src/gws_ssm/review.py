"""Analyst review queue: API + screen.

Routes (mounted by ``main.py``):
  GET  /review                                       the review queue screen (static HTML)
  GET  /review/queue                                 cases waiting on an analyst, oldest first
  POST /cases/{id}/documents/review                  confirm / correct a document's doubtful fields
  POST /cases/{id}/checkpoints/{checkpoint_id}/resolve   answer one human checkpoint

Each open checkpoint (see ``models/checkpoint.py``) is one thing the analyst must do. Resolving
one records the decision, then re-runs the orchestrator so the case moves on.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from gws_ssm.identity import Identity
from gws_ssm.effects import EffectNotRecorded, once
from gws_ssm.models.case import CaseStatus, Channel
from gws_ssm.models.checkpoint import Checkpoint, CheckpointType
from gws_ssm.models.renewal_state import CaseConflictError, RenewalStage, RenewalState, effect_key

logger = logging.getLogger(__name__)

_PAGE = Path(__file__).parent / "static" / "review.html"

ENTITY_FIELDS = (
    "legal_entity_id",
    "legal_entity_name",
    "contact_id",
    "contact_name",
    "billing_account_id",
    "ppid",
)
ENTITY_REQUIRED = ("legal_entity_id", "contact_id")


class _Store(Protocol):
    async def load(self, case_id: str) -> RenewalState | None: ...
    async def save(self, state: RenewalState) -> None: ...
    async def record_effect(self, state: RenewalState, key: str, value: Any) -> None: ...
    async def list_with_pending(self) -> list[RenewalState]: ...


class CheckpointNotOpen(ValueError):
    """The checkpoint was already resolved (maps to HTTP 409)."""


def needs_review(state: RenewalState) -> bool:
    return bool(state.open_checkpoints()) or any(d.doubtful_fields for d in state.case.documents)


def _checkpoint_dict(cp: Checkpoint) -> dict[str, Any]:
    return {
        "id": cp.id,
        "type": str(cp.type),
        "title": cp.title,
        "key": cp.key,
        "payload": cp.payload,
        "created_at": cp.created_at.isoformat(),
    }


def quote_view(state: RenewalState) -> dict[str, Any] | None:
    """The built quote, flattened for the quote-review screen."""
    q = state.quote
    if q is None:
        return None
    return {
        "quote_id": q.quote_id,
        "domain": q.domain,
        "operation_type": str(q.operation_type),
        "channel": q.channel,
        "start_date": q.start_date.isoformat() if q.start_date else None,
        "end_date": q.end_date.isoformat() if q.end_date else None,
        "term_months": q.term_months,
        "billing_frequency": q.billing_frequency,
        "legal_entity_id": q.legal_entity_id,
        "legal_entity_name": q.legal_entity_name,
        "billing_account_id": q.billing_account_id,
        "contact_id": q.contact_id,
        "partner_margin": q.partner_margin,
        "total_value": q.total_value,
        "lines": [
            {
                "sku_id": ln.sku_id,
                "sku_name": ln.sku_name,
                "operation_type": str(ln.operation_type),
                "quantity": ln.quantity,
                "list_price": ln.list_price,
                "discount": ln.discount,
                "net_price": ln.net_price,
                "entitlement_id": ln.entitlement_id,
                "errors": list(ln.validation_errors),
                "ramps": [r.model_dump() for r in ln.ramps],
            }
            for ln in q.lines
        ],
    }


def _pos_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit() and int(value) > 0:
        return int(value)
    return None


def _suggest_rows(state: RenewalState, earlier: list[tuple[str, list[Any]]]) -> list[dict[str, Any]]:
    """Starting SKU rows for a pricing screen, de-duplicated by SKU ID.

    ``earlier`` holds ``(source label, rows)`` pairs in priority order (the first source to name a
    SKU wins); the SKUs the intake agent read from the customer's documents come last. The prior
    contract's discount for a SKU is the fallback starting discount.
    """
    baseline_discounts = dict(state.prior_contract.discounts) if state.prior_contract else {}
    rows: dict[str, dict[str, Any]] = {}

    def add_row(sku_id: Any, name: Any, qty: Any, source: str, **extra: Any) -> None:
        if not isinstance(sku_id, str) or not sku_id.strip() or sku_id in rows:
            return
        # Stored year discounts may be [{"discount": x}, ...] (the quote builder's shape); screens want numbers.
        yearly = [y.get("discount") if isinstance(y, dict) else y for y in extra.get("year_discounts") or []]
        rows[sku_id] = {
            "sku_id": sku_id.strip(),
            "sku_name": name if isinstance(name, str) else "",
            "quantity": _pos_int(qty),
            "list_price": extra.get("list_price"),
            "discount": extra.get("discount", baseline_discounts.get(sku_id)),
            "year_discounts": yearly,
            "source": source,
        }

    for label, items in earlier:
        for s in items:
            if isinstance(s, dict):
                add_row(s.get("sku_id"), s.get("sku_name"), s.get("quantity"), label,
                        list_price=s.get("list_price"), discount=s.get("discount"),
                        year_discounts=s.get("year_discounts"))

    for d in state.case.documents:
        skus = d.extracted_fields.get("skus")
        for s in skus if isinstance(skus, list) else []:
            if isinstance(s, dict):
                add_row(s.get("sku_id"), s.get("sku_name"), s.get("quantity"), f"document {d.doc_id}")
    return list(rows.values())


def _confirmed_pricing_rows(state: RenewalState) -> list[Any]:
    confirmed = state.case.metadata.get("confirmed_pricing")
    skus = confirmed.get("skus") if isinstance(confirmed, dict) else None
    return skus if isinstance(skus, list) else []


def pricing_context(state: RenewalState) -> dict[str, Any]:
    """What the analyst needs to enter Skyvine-approved pricing, with suggested starting rows.

    Suggestions come from, in order: the previous pricing entered for this case (e.g. after a quote
    was sent back), the pricing confirmed with the sales specialist, then the SKUs the intake agent
    read from the customer's documents. The prior contract's per-SKU discounts are offered as a
    starting discount. Nothing here is authoritative; the analyst confirms every number.
    """
    baseline = state.prior_contract
    term = baseline.term_months if baseline else 12
    baseline_discounts = dict(baseline.discounts) if baseline else {}

    earlier: list[tuple[str, list[Any]]] = []
    previous = next(
        (c for c in reversed(state.checkpoints)
         if c.type == CheckpointType.SKYVINE_PRICING and c.decision and c.decision.get("skus")),
        None,
    )
    if previous:
        earlier.append(("previous entry", previous.decision["skus"]))
    earlier.append(("pricing confirmed with sales", _confirmed_pricing_rows(state)))
    suggested_rows = _suggest_rows(state, earlier)

    sent_back = next(
        (c.decision["note"] for c in reversed(state.checkpoints)
         if c.type == CheckpointType.QUOTE_REVIEW and c.decision and c.decision.get("action") == "send_back"),
        None,
    )
    return {
        "term_months": term,
        "years": max(term // 12, 1),
        "channel": str(state.case.channel),
        "partner_margin": baseline.partner_margin if baseline else None,
        "current_contract_id": baseline.subscription_id if baseline else None,
        "baseline_discounts": baseline_discounts,
        "suggested": suggested_rows,
        "sent_back_note": sent_back,
    }


def pricing_confirm_context(state: RenewalState) -> dict[str, Any]:
    """What the analyst needs to confirm year-by-year pricing with the sales specialist.

    Starting rows come from any earlier confirmation, then the SKUs read from the customer's
    documents (with the prior contract's discount as the first-year starting point; later years are
    left for the analyst, who must get them from sales).
    """
    b = state.prior_contract
    term = b.term_months if b else 12
    return {
        "sales_specialist_email": state.case.sales_specialist_email,
        "channel": str(state.case.channel),
        "term_months": term,
        "years": max(term // 12, 1),
        "plan": b.plan if b else None,
        "current_contract_id": b.subscription_id if b else None,
        "partner_margin": b.partner_margin if b else None,
        "baseline_discounts": dict(b.discounts) if b else {},
        "baseline_conflicts_open": bool(state.open_checkpoints(CheckpointType.BASELINE_CONFLICTS)),
        "suggested": _suggest_rows(state, [("earlier confirmation", _confirmed_pricing_rows(state))]),
    }


BASELINE_FIELDS = (
    "off_domain_email", "subscription_id", "plan", "channel", "contract_start", "contract_end",
    "billing_id", "billing_frequency", "partner_margin", "discounts",
)
_CONFLICT_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s*:\s*(.+)$", re.S)
_SAYS_RE = re.compile(r"([A-Za-z][\w ./-]*?)\s+says\s+([^,;]+)")


def parse_conflict(text: str) -> dict[str, Any]:
    """Best-effort reading of a conflict the reconciliation agent wrote as prose.

    The agent is asked for ``"<field>: <Source> says <value>, <Source> says <value>"``. When a
    line follows that shape and names a baseline field, each source's value becomes a one-click
    option on the screen; any other wording is shown as-is and the analyst edits the field by hand.
    """
    m = _CONFLICT_RE.match(text)
    field = m.group(1) if m and m.group(1) in BASELINE_FIELDS else None
    options = []
    if m and field:
        options = [
            {"source": src.strip(), "value": val.strip().rstrip(".")}
            for src, val in _SAYS_RE.findall(m.group(2))
        ]
    return {"text": text, "field": field, "options": options if len(options) >= 2 else []}


def _date_only(dt: Any) -> str | None:
    return dt.date().isoformat() if dt else None


def baseline_view(state: RenewalState) -> dict[str, Any] | None:
    """The reconciled baseline and the conflicts found while building it."""
    b = state.prior_contract
    if b is None:
        return None
    return {
        "domain": b.domain,
        "sources": list(b.sources),
        "term_months": b.term_months,
        "fields": {
            "off_domain_email": b.off_domain_email,
            "subscription_id": b.subscription_id,
            "plan": b.plan,
            "channel": str(b.channel) if b.channel else None,
            "contract_start": _date_only(b.contract_start),
            "contract_end": _date_only(b.contract_end),
            "billing_id": b.billing_id,
            "billing_frequency": b.billing_frequency,
            "partner_margin": b.partner_margin,
            "discounts": dict(b.discounts),
        },
        "conflicts": [parse_conflict(t) for t in b.source_conflicts],
    }


def queue_item(state: RenewalState) -> dict[str, Any]:
    """Flatten a case into what the review screen needs."""
    docs = []
    for d in state.case.documents:
        docs.append(
            {
                "doc_id": d.doc_id,
                "doc_type": d.doc_type,
                "ocr_confidence": d.ocr_confidence,
                "extracted_fields": d.extracted_fields,
                "doubtful": [
                    {"field": f, "value": d.extracted_fields.get(f), "present": f in d.extracted_fields}
                    for f in d.doubtful_fields
                ],
            }
        )
    return {
        "case_id": state.case_id,
        "customer_name": state.case.customer_name,
        "domain": state.case.domain,
        "stage": str(state.stage),
        "status": str(state.case.status),
        "channel": str(state.case.channel),
        "vector_case_url": state.case.vector_case_url,
        "updated_at": state.updated_at.isoformat(),
        "pending_items": list(state.analyst_pending_items),
        "checkpoints": [_checkpoint_dict(c) for c in state.open_checkpoints()],
        "doubtful_count": sum(len(d.doubtful_fields) for d in state.case.documents),
        "documents": docs,
        "shadow_mode": state.shadow_mode,
        "quote": quote_view(state),
        "skyvine_request_text": state.skyvine_request_text,
        "pricing": pricing_context(state) if state.open_checkpoints(CheckpointType.SKYVINE_PRICING) else None,
        "baseline": baseline_view(state) if state.open_checkpoints(CheckpointType.BASELINE_CONFLICTS) else None,
        "pricing_confirm": (
            pricing_confirm_context(state) if state.open_checkpoints(CheckpointType.PRICING_CONFIRM) else None
        ),
        "agreement": agreement_context(state) if state.open_checkpoints(CheckpointType.AGREEMENT_REVIEW) else None,
        "close_out": close_out_context(state) if state.open_checkpoints(CheckpointType.CLOSE_OUT) else None,
    }


# ── Field review ──────────────────────────────────────────────────────────────


class ReviewPayload(BaseModel):
    doc_id: str
    corrections: dict[str, Any] = Field(default_factory=dict)  # field -> corrected value
    confirmed: list[str] = Field(default_factory=list)  # fields accepted as extracted
    analyst_email: str = ""


def apply_review(state: RenewalState, payload: ReviewPayload) -> dict[str, Any]:
    """Apply an analyst's decisions to one document. Mutates ``state``.

    Only fields currently flagged as doubtful can be reviewed. A field in ``corrections``
    gets the new value; a field in ``confirmed`` keeps what was extracted. Both are removed
    from ``doubtful_fields``. When a document has no doubtful fields left, its field-review
    checkpoint is resolved.
    """
    doc = next((d for d in state.case.documents if d.doc_id == payload.doc_id), None)
    if doc is None:
        raise KeyError(f"Document {payload.doc_id!r} not found on case {state.case_id}")

    decided = set(payload.corrections) | set(payload.confirmed)
    unknown = decided - set(doc.doubtful_fields)
    if unknown:
        raise ValueError(f"Not flagged as doubtful: {sorted(unknown)}")
    if not decided:
        raise ValueError("Nothing to review: send corrections and/or confirmed fields")

    for field, value in payload.corrections.items():
        doc.extracted_fields[field] = value
    doc.doubtful_fields = [f for f in doc.doubtful_fields if f not in decided]

    if not doc.doubtful_fields:
        for cp in state.open_checkpoints():
            is_field_review = cp.type == CheckpointType.FIELD_REVIEW and cp.key == doc.doc_id
            # Tasks migrated from the old string list are matched by their wording.
            is_legacy = cp.type == CheckpointType.TASK and cp.title.startswith("Review") and doc.doc_id in cp.title
            if is_field_review or is_legacy:
                state.resolve_checkpoint(cp, payload.analyst_email, {"via": "field_review"})

    state.add_audit(
        "analyst",
        "doubtful_fields_reviewed",
        source_ref=doc.doc_id,
        by=payload.analyst_email,
        corrected=sorted(payload.corrections),
        confirmed=sorted(payload.confirmed),
        remaining=len(doc.doubtful_fields),
    )
    return {"doc_id": doc.doc_id, "remaining_doubtful": list(doc.doubtful_fields)}


# ── Checkpoint decisions ──────────────────────────────────────────────────────


class ResolvePayload(BaseModel):
    decision: dict[str, Any] = Field(default_factory=dict)
    analyst_email: str = ""


def _clean(value: Any) -> str:
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def _decide_entity(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Validate an entity choice and store it where the orchestrator and quote builder read it.

    ``decision`` is either ``{"candidate_index": n}`` (pick one of the agent's candidates) or
    ``{"manual": {...}}`` (analyst enters the IDs). Only known entity fields are kept.
    """
    if "candidate_index" in decision:
        candidates = cp.payload.get("candidates") or []
        idx = decision["candidate_index"]
        if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(candidates):
            raise ValueError(f"candidate_index must be 0..{len(candidates) - 1}")
        source, mode = candidates[idx], "candidate"
    elif isinstance(decision.get("manual"), dict):
        source, mode = decision["manual"], "manual"
    else:
        raise ValueError("Send either candidate_index or manual")

    chosen = {k: v for k in ENTITY_FIELDS if (v := _clean(source.get(k)))}
    missing = [k for k in ENTITY_REQUIRED if k not in chosen]
    if missing:
        hint = " (enter it manually)" if mode == "candidate" else ""
        raise ValueError(f"Missing required field(s): {', '.join(missing)}{hint}")

    state.case.metadata["entity_resolution"] = {**chosen, "auto_resolved": True, "source": "analyst"}
    out: dict[str, Any] = {"mode": mode, "entity": chosen}
    if mode == "candidate":
        out["candidate_index"] = decision["candidate_index"]
    return out


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _decide_quote_review(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Approve the built quote for submission, or send it back for new pricing.

    ``{"action": "approve", "approval_reason": str, "acknowledged_issues": bool}`` records the
    (possibly edited) approval reason, remembers the Vector quote ID and moves the case to the
    APPROVAL stage. Outside shadow mode the endpoint then submits the quote to Vector; the
    ``will_submit`` flag in the returned decision tells it to.

    ``{"action": "send_back", "note": str}`` discards the quote and the approved pricing, so the
    case asks for new Skyvine-approved pricing on its next run.
    """
    action = decision.get("action")

    if action == "approve":
        quote = state.quote
        if quote is None:
            raise ValueError("This case has no quote to approve")
        reason = _text(decision.get("approval_reason"))
        if not reason:
            raise ValueError("Enter the approval reason")
        if "[MISSING]" in reason:
            raise ValueError("Replace the [MISSING] placeholders in the approval reason first")
        issues = cp.payload.get("issues") or []
        if issues and decision.get("acknowledged_issues") is not True:
            raise ValueError(f"Acknowledge the {len(issues)} validation issue(s) before approving")
        if not state.shadow_mode and not quote.quote_id:
            raise ValueError("The quote was not created in Vector (no quote ID), so it cannot be submitted")

        will_submit = not state.shadow_mode
        state.approval_reason_text = reason
        if quote.quote_id:
            state.case.quote_id = quote.quote_id
        if will_submit:
            state.case.status = CaseStatus.QUOTE_SUBMITTED
        state.stage = RenewalStage.APPROVAL
        return {
            "action": "approve",
            "approval_reason": reason,
            "acknowledged_issues": bool(issues),
            "will_submit": will_submit,
            "submitted": False,
        }

    if action == "send_back":
        note = _text(decision.get("note"))
        if not note:
            raise ValueError("Say what needs to change")
        state.case.metadata.pop("approved_skus", None)
        flag_orphan(state, "quote", (state.quote.quote_id if state.quote else None) or state.case.quote_id,
                    "sent back for new pricing")
        state.quote = None
        state.case.quote_id = None       # the replacement quote gets a new ID; nothing may use the old one
        return {"action": "send_back", "note": note}

    raise ValueError("action must be 'approve' or 'send_back'")


def _number(value: Any, label: str, field: str, lo: float, hi: float | None = None, *, strict_lo: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label}: {field} must be a number")
    if value < lo or (strict_lo and value == lo) or (hi is not None and value > hi):
        bound = f"greater than {lo:g}" if strict_lo else f"at least {lo:g}"
        raise ValueError(f"{label}: {field} must be {bound}" + (f" and at most {hi:g}" if hi is not None else ""))
    return float(value)


def _decide_skyvine_pricing(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Store the Skyvine-approved SKU pricing where the quote stage reads it.

    ``{"skus": [{"sku_id", "sku_name"?, "quantity", "list_price", "discount" | "year_discounts"}], "approval_ref"?}``

    ``list_price`` is per seat per month (the quote builder multiplies by quantity and 12). For a
    multi-year term there must be one discount per contract year, because the quote validator
    expects one ramp per year; the first year's discount is also stored as the line discount.
    """
    rows = decision.get("skus")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Add at least one SKU")
    years = max((state.prior_contract.term_months if state.prior_contract else 12) // 12, 1)

    approved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            raise ValueError(f"Row {i}: invalid entry")
        sku_id = _text(r.get("sku_id"))
        if not sku_id:
            raise ValueError(f"Row {i}: SKU ID is required")
        if sku_id in seen:
            raise ValueError(f"{sku_id}: listed more than once")
        seen.add(sku_id)

        qty = r.get("quantity")
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not float(qty).is_integer() or qty < 1:
            raise ValueError(f"{sku_id}: quantity must be a whole number of at least 1")
        list_price = _number(r.get("list_price"), sku_id, "list price", 0, strict_lo=True)

        yearly = r.get("year_discounts")
        if isinstance(yearly, list) and yearly:
            if len(yearly) != years:
                raise ValueError(f"{sku_id}: enter {years} yearly discount(s) to match the {years * 12}-month term")
            discounts = [_number(y.get("discount") if isinstance(y, dict) else y, sku_id, "discount", 0, 100) for y in yearly]
        elif years > 1:
            raise ValueError(f"{sku_id}: enter {years} yearly discounts to match the {years * 12}-month term")
        else:
            discounts = [_number(r.get("discount"), sku_id, "discount", 0, 100)]

        line: dict[str, Any] = {
            "sku_id": sku_id,
            "sku_name": _text(r.get("sku_name")) or sku_id,
            "quantity": int(qty),
            "list_price": list_price,
            "discount": discounts[0],
        }
        if years > 1 or isinstance(yearly, list) and yearly:
            line["year_discounts"] = [{"discount": d} for d in discounts]  # the quote builder's shape
        approved.append(line)

    ref = _text(decision.get("approval_ref"))
    if len(ref) > 200:
        raise ValueError("Approval reference is too long (200 characters at most)")

    state.case.metadata["approved_skus"] = approved
    state.case.metadata["list_prices"] = {s["sku_id"]: s["list_price"] for s in approved}
    if ref:
        state.case.metadata["skyvine_approval_ref"] = ref
    return {"skus": approved, "approval_ref": ref}


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    value = value.strip()
    if len(value) > 200:
        raise ValueError(f"{label} is too long (200 characters at most)")
    return value or None


def _optional_date(value: Any, label: str) -> datetime | None:
    text = _optional_text(value, label)
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{label} must be a date like 2025-01-31") from None


def _decide_baseline(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Confirm the renewal baseline, applying any corrections, and clear its source conflicts.

    ``{"baseline": {field: value, ...}}`` holds the values being confirmed (only editable fields;
    send every field to confirm it as shown). Contract dates drive the term used for pricing and
    the quote, so they are validated as a pair.
    """
    b = state.prior_contract
    if b is None:
        raise ValueError("This case has no baseline to confirm")
    given = decision.get("baseline")
    if not isinstance(given, dict) or not given:
        raise ValueError("Send the baseline values you are confirming")
    unknown = sorted(set(given) - set(BASELINE_FIELDS))
    if unknown:
        raise ValueError(f"Not editable: {', '.join(unknown)}")

    updates: dict[str, Any] = {}
    for field in ("subscription_id", "plan", "billing_id", "billing_frequency"):
        if field in given:
            updates[field] = _optional_text(given[field], field.replace("_", " ").capitalize())
    if "off_domain_email" in given:
        email = _optional_text(given["off_domain_email"], "Off-domain email")
        if email and not _EMAIL_RE.match(email):
            raise ValueError("Off-domain email is not a valid email address")
        updates["off_domain_email"] = email
    if "channel" in given:
        raw = _optional_text(given["channel"], "Channel")
        try:
            updates["channel"] = Channel(raw) if raw else None
        except ValueError:
            raise ValueError(f"Channel must be one of: {', '.join(c.value for c in Channel)}") from None
    for field, label in (("contract_start", "Contract start"), ("contract_end", "Contract end")):
        if field in given:
            updates[field] = _optional_date(given[field], label)
    if "partner_margin" in given:
        pm = given["partner_margin"]
        if pm is None or pm == "":
            updates["partner_margin"] = None
        else:
            updates["partner_margin"] = _number(pm, "Partner margin", "value", 0, 100)
    if "discounts" in given:
        disc = given["discounts"]
        if not isinstance(disc, dict):
            raise ValueError("Discounts must be a SKU → percentage map")
        updates["discounts"] = {}
        for sku, pct in disc.items():
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError("Every discount needs a SKU ID")
            updates["discounts"][sku.strip()] = _number(pct, sku, "discount", 0, 100)

    start = updates.get("contract_start", b.contract_start)
    end = updates.get("contract_end", b.contract_end)
    if start and end and end <= start:
        raise ValueError("Contract end must be after the contract start")

    resolved = list(b.source_conflicts)
    confirmed = b.model_copy(update={**updates, "source_conflicts": []})
    state.prior_contract = confirmed
    state.case.prior_contract = confirmed
    return {
        "baseline": {
            k: (v.isoformat() if isinstance(v, datetime) else str(v) if isinstance(v, Channel) else v)
            for k, v in updates.items()
        },
        "resolved_conflicts": resolved,
    }


CONFIRM_METHODS = ("chat", "email", "call", "meeting", "other")


def _confirmed_by(decision: dict[str, Any], ack_message: str, who_message: str) -> tuple[str, str, str]:
    """Shared check for 'I confirmed this with <person> by <method>': returns (who, method, notes)."""
    if decision.get("confirmed") is not True:
        raise ValueError(ack_message)
    who = _text(decision.get("confirmed_with"))
    if not who or not _EMAIL_RE.match(who):
        raise ValueError(who_message)
    method = _text(decision.get("method"))
    if method not in CONFIRM_METHODS:
        raise ValueError(f"Say how it was confirmed: {', '.join(CONFIRM_METHODS)}")
    notes = _text(decision.get("notes"))
    if len(notes) > 2000:
        raise ValueError("Notes are too long (2000 characters at most)")
    return who, method, notes


def _decide_pricing_confirm(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Record that year-by-year pricing was confirmed with the sales specialist, and what it was.

    ``{"confirmed": true, "confirmed_with": email, "method": "chat|email|call|meeting|other",
    "skus": [{"sku_id", "sku_name"?, "quantity", "discounts": [one % per contract year]}],
    "notes"?}``. The result is kept in ``case.metadata["confirmed_pricing"]`` and offered as
    starting rows on the Skyvine pricing screen. It does not itself change what is sent to Vector.
    """
    who, method, notes = _confirmed_by(
        decision, "Confirm that you checked these figures with the sales specialist",
        "Enter the sales specialist's email address",
    )

    rows = decision.get("skus")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Add at least one SKU")
    years = max((state.prior_contract.term_months if state.prior_contract else 12) // 12, 1)

    confirmed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            raise ValueError(f"Row {i}: invalid entry")
        sku_id = _text(r.get("sku_id"))
        if not sku_id:
            raise ValueError(f"Row {i}: SKU ID is required")
        if sku_id in seen:
            raise ValueError(f"{sku_id}: listed more than once")
        seen.add(sku_id)
        qty = r.get("quantity")
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not float(qty).is_integer() or qty < 1:
            raise ValueError(f"{sku_id}: quantity must be a whole number of at least 1")
        discounts = r.get("discounts")
        if not isinstance(discounts, list) or len(discounts) != years:
            raise ValueError(f"{sku_id}: enter {years} yearly discount(s) to match the {years * 12}-month term")
        values = [_number(d, sku_id, "discount", 0, 100) for d in discounts]
        confirmed.append({
            "sku_id": sku_id,
            "sku_name": _text(r.get("sku_name")) or sku_id,
            "quantity": int(qty),
            "discount": values[0],
            "year_discounts": values,
        })

    record = {"skus": confirmed, "confirmed_with": who, "method": method, "notes": notes}
    state.case.metadata["confirmed_pricing"] = record
    return record


PARTY_FIELDS = ("legal_entity_id", "legal_entity_name", "billing_account_id", "contact_id")
_NEEDS_REDRAFT_STAGES = (RenewalStage.AGREEMENT, RenewalStage.CLOSE)


def agreement_context(state: RenewalState) -> dict[str, Any]:
    """What the analyst needs to supply the agreement parties and to review the draft."""
    meta = state.case.metadata
    entity = meta.get("entity_resolution") or {}
    previous = meta.get("agreement_previous_parties") or {}
    from_entity = {k: entity[k] for k in PARTY_FIELDS if entity.get(k)}
    q = state.quote
    redraft_note = next(
        (c.decision["note"] for c in reversed(state.checkpoints)
         if c.type == CheckpointType.AGREEMENT_REVIEW and c.decision and c.decision.get("action") == "redraft"),
        None,
    )
    return {
        "domain": state.case.domain,
        "channel": str(state.case.channel),
        "sales_specialist_email": state.case.sales_specialist_email,
        "quote_id": state.case.quote_id,
        "agreement_id": state.agreement_draft_id,
        "term_months": q.term_months if q else (state.prior_contract.term_months if state.prior_contract else 12),
        "total_value": q.total_value if q else None,
        "parties": {
            "bill_to": meta.get("bill_to") or {},
            "ship_to": meta.get("ship_to") or {},
            "signer_id": meta.get("signer_id") or "",
        },
        # Starting values: what was entered before a re-draft, else the entity chosen earlier.
        "prefill": {
            "bill_to": previous.get("bill_to") or from_entity,
            "ship_to": previous.get("ship_to") or from_entity,
            "signer_id": previous.get("signer_id") or entity.get("contact_id") or "",
        },
        "redraft_note": redraft_note,
        "can_redraft": state.stage in _NEEDS_REDRAFT_STAGES and state.booking_order_id is None and not state.provisioning_ok,
    }


def _party(raw: Any, label: str, required: tuple[str, ...]) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} is required")
    out = {k: v for k in PARTY_FIELDS if (v := _clean(raw.get(k)))}
    missing = [k for k in required if k not in out]
    if missing:
        raise ValueError(f"{label}: {', '.join(missing)} required")
    return out


def flag_orphan(state: RenewalState, kind: str, vector_id: str | None, why: str) -> None:
    """Ask the analyst to withdraw a quote or agreement in Vector that this case has just replaced.

    Vector's connector has no way to cancel one, so it is tracked as a task (shown under "Pending
    tasks") rather than left behind unnoticed. Shadow mode created nothing, so there is nothing to withdraw.
    """
    if state.shadow_mode or not vector_id:
        return
    state.add_checkpoint(
        CheckpointType.TASK,
        f"Withdraw the superseded {kind} {vector_id} in Vector ({why}).",
        key=f"orphan:{kind}:{vector_id}",
        payload={"kind": kind, "vector_id": vector_id, "opportunity_id": state.case.opportunity_id, "why": why},
    )


def open_orphans(state: RenewalState) -> list[Checkpoint]:
    return [c for c in state.open_checkpoints(CheckpointType.TASK) if c.key.startswith("orphan:")]


def _decide_agreement(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Answer an agreement checkpoint; what is asked depends on its ``key``.

    ``parties_needed`` (nothing is drafted until this is answered): ``{"bill_to", "ship_to",
    "signer_id", "custom_terms"?}``. ``drafted``: ``{"action": "confirm", ...confirmation}`` once the
    draft was confirmed with the customer through sales, or ``{"action": "redraft", "note"}`` to
    collect the parties again and draft a new agreement. ``custom_terms`` / ``partner_notified``:
    ``{"acknowledged": true}``.
    """
    meta = state.case.metadata

    if cp.key == "parties_needed":
        bill_to = _party(decision.get("bill_to"), "Bill-to", ("legal_entity_id", "billing_account_id"))
        ship_to = _party(decision.get("ship_to"), "Ship-to", ("legal_entity_id",))
        signer = _clean(decision.get("signer_id"))
        if not signer:
            raise ValueError("Signer is required")
        custom = decision.get("custom_terms") is True
        if custom:
            bill_to["custom_terms"] = True  # the drafter routes these to DPO/DSS instead of drafting
        meta["bill_to"], meta["ship_to"], meta["signer_id"] = bill_to, ship_to, signer
        meta.pop("agreement_previous_parties", None)
        return {"bill_to": bill_to, "ship_to": ship_to, "signer_id": signer, "custom_terms": custom}

    if cp.key == "drafted":
        action = decision.get("action")
        if action == "confirm":
            who, method, notes = _confirmed_by(
                decision, "Confirm that the draft was checked with the customer through sales",
                "Enter the email of the person you confirmed it with",
            )
            record = {"agreement_id": state.agreement_draft_id, "confirmed_with": who, "method": method, "notes": notes}
            meta["agreement_confirmation"] = record
            return {"action": "confirm", **record}
        if action == "redraft":
            note = _text(decision.get("note"))
            if not note:
                raise ValueError("Say what is wrong with the draft")
            if not (state.stage in _NEEDS_REDRAFT_STAGES and state.booking_order_id is None and not state.provisioning_ok):
                raise ValueError("The case has already moved past drafting, so the agreement can't be re-drafted here")
            meta["agreement_previous_parties"] = {
                "bill_to": meta.get("bill_to") or {}, "ship_to": meta.get("ship_to") or {},
                "signer_id": meta.get("signer_id") or "",
            }
            for k in ("bill_to", "ship_to", "signer_id"):
                meta.pop(k, None)
            flag_orphan(state, "agreement", state.agreement_draft_id, "re-drafted")
            state.agreement_draft_id = None
            state.stage = RenewalStage.AGREEMENT
            return {"action": "redraft", "note": note}
        raise ValueError("action must be 'confirm' or 'redraft'")

    # custom_terms, partner_notified, and checkpoints raised before keys existed: just acknowledge.
    if decision.get("acknowledged") is not True:
        raise ValueError("Tick the box to confirm this has been dealt with")
    return {"acknowledged": True, "note": _text(decision.get("note"))[:2000]}


POST_METHODS = ("chat", "manual", "none")


def close_out_context(state: RenewalState) -> dict[str, Any]:
    """What the analyst needs to finish a provisioned case: the draft update and the case's key IDs."""
    cp = next(iter(state.open_checkpoints(CheckpointType.CLOSE_OUT)), None)
    q = state.quote
    return {
        "domain": state.case.domain,
        "customer_name": state.case.customer_name,
        "opportunity_id": state.case.opportunity_id,
        "quote_id": state.case.quote_id,
        "agreement_id": state.agreement_draft_id,
        "order_id": state.booking_order_id,
        "skyvine_request_id": state.case.skyvine_request_id,
        "provisioning_ok": bool(state.provisioning_ok),
        "simulated": bool(cp and cp.payload.get("simulated")),   # shadow mode: nothing was provisioned
        "term_months": q.term_months if q else None,
        "total_value": q.total_value if q else None,
        "has_chat_space": bool(state.case.chat_space_id),
        "draft_message": (cp.payload.get("draft_message") if cp else "") or "",
    }


def _decide_close_out(state: RenewalState, cp: Checkpoint, decision: dict[str, Any]) -> dict[str, Any]:
    """Finish the case: record how the close-out update was handled and that Vector is closed.

    ``{"post_method": "chat" | "manual" | "none", "message"?, "vector_case_closed": true, "notes"?}``.
    ``chat`` posts ``message`` to the case's Chat space (the endpoint sends it, outside shadow mode);
    ``manual`` means the analyst posted it themselves; ``none`` needs a note saying why. There is no
    API to close a Vector case, so the analyst closes it there and ticks the box. The case then
    becomes DONE / CLOSED.
    """
    if orphans := open_orphans(state):
        raise ValueError(
            "Withdraw the superseded quote/agreement in Vector first, then mark it done under Pending tasks: "
            + "; ".join(f"{c.payload.get('kind')} {c.payload.get('vector_id')}" for c in orphans)
        )
    method = _text(decision.get("post_method"))
    if method not in POST_METHODS:
        raise ValueError(f"Say how the close-out update was handled: {', '.join(POST_METHODS)}")
    message = _text(decision.get("message"))
    notes = _text(decision.get("notes"))
    if len(message) > 4000:
        raise ValueError("The message is too long (4000 characters at most)")
    if len(notes) > 2000:
        raise ValueError("Notes are too long (2000 characters at most)")
    if method == "chat":
        if not message:
            raise ValueError("Enter the message to post")
        if "[MISSING]" in message:
            raise ValueError("Replace the [MISSING] placeholders in the message first")
        if not state.case.chat_space_id:
            raise ValueError("This case has no Chat space to post to")
    if method == "none" and not notes:
        raise ValueError("Say why no close-out update was needed")
    if decision.get("vector_case_closed") is not True:
        raise ValueError("Close the case in Vector first, then tick the box")

    state.stage = RenewalStage.DONE
    state.case.status = CaseStatus.CLOSED
    return {
        "post_method": method,
        "message": message if method == "chat" else "",
        "will_post": method == "chat" and not state.shadow_mode,
        "posted": False,
        "vector_case_closed": True,
        "notes": notes,
    }


_DECISIONS: dict[CheckpointType, Callable[[RenewalState, Checkpoint, dict[str, Any]], dict[str, Any]]] = {
    CheckpointType.CLOSE_OUT: _decide_close_out,
    CheckpointType.AGREEMENT_REVIEW: _decide_agreement,
    CheckpointType.PRICING_CONFIRM: _decide_pricing_confirm,
    CheckpointType.BASELINE_CONFLICTS: _decide_baseline,
    CheckpointType.ENTITY_CHOICE: _decide_entity,
    CheckpointType.QUOTE_REVIEW: _decide_quote_review,
    CheckpointType.SKYVINE_PRICING: _decide_skyvine_pricing,
}


def apply_checkpoint_decision(
    state: RenewalState, checkpoint_id: str, decision: dict[str, Any], by: str = ""
) -> Checkpoint:
    """Validate and record the analyst's answer to one checkpoint. Mutates ``state``.

    Types without a dedicated decision handler are simply acknowledged. Nothing is changed when
    validation fails.
    """
    cp = state.find_checkpoint(checkpoint_id)
    if cp is None:
        raise KeyError(f"Checkpoint {checkpoint_id!r} not found on case {state.case_id}")
    if not cp.is_open:
        raise CheckpointNotOpen(f"Checkpoint {checkpoint_id!r} is already resolved")

    if cp.type == CheckpointType.FIELD_REVIEW:
        doc = next((d for d in state.case.documents if d.doc_id == cp.key), None)
        if doc is not None and doc.doubtful_fields:
            raise ValueError("Resolve this by reviewing the document's doubtful fields")

    handler = _DECISIONS.get(cp.type)
    recorded = handler(state, cp, decision) if handler else dict(decision)

    state.resolve_checkpoint(cp, by, recorded)
    state.add_audit(
        "analyst",
        "checkpoint_resolved",
        source_ref=cp.id,
        by=by,
        checkpoint_type=str(cp.type),
        key=cp.key,
    )
    return cp


# ── Router ────────────────────────────────────────────────────────────────────


async def _save_or_409(store: _Store, state: RenewalState) -> None:
    """Save the analyst's change; if the case moved on meanwhile, refuse rather than overwrite it."""
    try:
        await store.save(state)
    except CaseConflictError as e:
        raise HTTPException(
            status_code=409,
            detail="This case was changed while you were working on it. Reload it and try again.",
        ) from e


def build_router(
    store: _Store,
    run_case: Callable[[str], Awaitable[None]] | None = None,
    submit_quote: Callable[[str, str], Awaitable[Any]] | None = None,
    post_update: Callable[[str, str], Awaitable[Any]] | None = None,
    authenticate: Callable[..., Awaitable[Identity]] | None = None,
) -> APIRouter:
    """``run_case`` is called in the background after a decision so the case moves on.

    ``submit_quote(quote_id, approval_reason)`` submits an approved quote to Vector, and
    ``post_update(chat_space_id, text)`` posts the close-out update to the case's Chat space. Each is
    only called outside shadow mode, before anything is saved, so a failure leaves the case untouched.

    ``authenticate`` (see ``gws_ssm.identity``) is required on every route here. When it yields a
    verified identity, that email is what gets recorded and the ``analyst_email`` the client sent is
    ignored. Without it the client's claim is used, which is only fit for local use.
    """
    async def anonymous() -> Identity:
        return Identity()

    authenticate = authenticate or anonymous
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get("/review/whoami")
    async def whoami(identity: Identity = Depends(authenticate)) -> dict[str, Any]:
        return {"email": identity.email, "verified": identity.verified}

    @router.get("/review", include_in_schema=False)
    async def review_page() -> FileResponse:
        return FileResponse(_PAGE, media_type="text/html")

    @router.get("/review/queue")
    async def review_queue() -> dict[str, Any]:
        states = [s for s in await store.list_with_pending() if needs_review(s)]
        states.sort(key=lambda s: s.updated_at)  # longest-waiting first
        return {"count": len(states), "items": [queue_item(s) for s in states]}

    @router.post("/cases/{case_id}/documents/review")
    async def review_document(
        case_id: str, payload: ReviewPayload, background_tasks: BackgroundTasks,
        identity: Identity = Depends(authenticate),
    ) -> dict[str, Any]:
        payload.analyst_email = identity.attribute(payload.analyst_email)
        state = await store.load(case_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
        try:
            result = apply_review(state, payload)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e.args[0])) from e
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        await _save_or_409(store, state)
        if run_case and not any(d.doubtful_fields for d in state.case.documents):
            background_tasks.add_task(run_case, case_id)  # nothing left to review: move on
        return {"case_id": case_id, **result, "pending_items": state.analyst_pending_items}

    @router.post("/cases/{case_id}/checkpoints/{checkpoint_id}/resolve")
    async def resolve_checkpoint(
        case_id: str, checkpoint_id: str, payload: ResolvePayload, background_tasks: BackgroundTasks,
        identity: Identity = Depends(authenticate),
    ) -> dict[str, Any]:
        payload.analyst_email = identity.attribute(payload.analyst_email)
        state = await store.load(case_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
        try:
            cp = apply_checkpoint_decision(state, checkpoint_id, payload.decision, payload.analyst_email)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e.args[0])) from e
        except CheckpointNotOpen as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e

        decision = cp.decision or {}
        if decision.get("will_submit"):
            if submit_quote is None:
                raise HTTPException(status_code=503, detail="Submitting quotes to Vector is not configured")
            quote_id, reason = state.case.quote_id or "", state.approval_reason_text or ""
            try:
                # Once per checkpoint: if saving the decision is refused below and the analyst tries
                # again, the quote is not submitted a second time.
                await once(store, state, effect_key("submit_quote", cp.id), lambda: submit_quote(quote_id, reason))
            except EffectNotRecorded as e:
                logger.exception("Quote for case %s was submitted but not recorded", case_id)
                raise HTTPException(
                    status_code=502,
                    detail="The quote was submitted to Vector but this could not be recorded. "
                    "Check Vector before trying again.",
                ) from e
            except Exception as e:  # nothing has been saved yet, so the case is unchanged
                logger.exception("Vector quote submission failed for case %s", case_id)
                raise HTTPException(
                    status_code=502,
                    detail=f"Could not submit the quote to Vector ({type(e).__name__}). Nothing was changed.",
                ) from e
            decision["submitted"] = True
            state.add_audit(
                "analyst", "quote_submitted", source_ref=state.case.quote_id, by=payload.analyst_email
            )

        if decision.get("will_post"):
            if post_update is None:
                raise HTTPException(status_code=503, detail="Posting to Google Chat is not configured")
            space, message = state.case.chat_space_id or "", decision.get("message", "")
            try:
                await once(store, state, effect_key("post_update", cp.id), lambda: post_update(space, message))
            except EffectNotRecorded as e:
                logger.exception("Close-out update for case %s was posted but not recorded", case_id)
                raise HTTPException(
                    status_code=502,
                    detail="The update was posted to Google Chat but this could not be recorded. "
                    "Check the space before trying again.",
                ) from e
            except Exception as e:  # nothing has been saved yet, so the case is unchanged
                logger.exception("Posting the close-out update failed for case %s", case_id)
                raise HTTPException(
                    status_code=502,
                    detail=f"Could not post to Google Chat ({type(e).__name__}). Nothing was changed.",
                ) from e
            decision["posted"] = True
            state.add_audit("analyst", "close_out_posted", source_ref=cp.id, by=payload.analyst_email)

        if cp.type == CheckpointType.CLOSE_OUT:
            state.add_audit("analyst", "case_closed", source_ref=state.case_id, by=payload.analyst_email)

        await _save_or_409(store, state)
        if run_case:
            background_tasks.add_task(run_case, case_id)
        return {
            "case_id": case_id,
            "checkpoint_id": cp.id,
            "status": str(cp.status),
            "pending_items": state.analyst_pending_items,
        }

    return router
