"""Pricing-confirm checkpoint: context, decision validation and the hand-off to Skyvine pricing."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import Document, PriorContractData, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import (
    apply_checkpoint_decision,
    build_router,
    pricing_confirm_context,
    pricing_context,
    queue_item,
)


def make_state(*, months: int | None = None, docs=None, discounts=None, specialist="sales@x.com"):
    s = RenewalState(
        case_id="c1",
        stage=RenewalStage.PRICING,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme",
                         sales_specialist_email=specialist),
    )
    if months is not None or discounts:
        s.prior_contract = PriorContractData(
            domain="acme.com", plan="Business Standard", subscription_id="SUB-1", partner_margin=5.0,
            discounts=discounts or {},
            contract_start=datetime(2025, 1, 1) if months else None,
            contract_end=datetime(2025 + months // 12 - 1, 12, 31) if months else None,
        )
    s.case.documents = docs or []
    cp = s.add_checkpoint(CheckpointType.PRICING_CONFIRM, "Confirm year-by-year pricing with sales")
    return s, cp.id


def decision(**over):
    base = {
        "confirmed": True, "confirmed_with": "sales@x.com", "method": "chat",
        "skus": [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500, "discounts": [20]}],
    }
    return {**base, **over}


def order_doc() -> Document:
    return Document(
        doc_id="order.pdf", doc_type="order_form",
        extracted_fields={"skus": [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500},
                                   {"sku_id": "GWS-BP", "quantity": 50}]},
    )


# ── context ──────────────────────────────────────────────────────────────────

def test_context_without_a_baseline_or_documents():
    s, _ = make_state(specialist=None)
    ctx = pricing_confirm_context(s)
    assert ctx["sales_specialist_email"] is None and ctx["years"] == 1 and ctx["suggested"] == []
    assert ctx["baseline_conflicts_open"] is False


def test_context_summarises_the_baseline_and_suggests_document_skus():
    s, _ = make_state(months=24, docs=[order_doc()], discounts={"GWS-BS": 20.0})
    ctx = pricing_confirm_context(s)

    assert ctx["sales_specialist_email"] == "sales@x.com"
    assert ctx["years"] == 2 and ctx["term_months"] == 24 and ctx["plan"] == "Business Standard"
    assert ctx["partner_margin"] == 5.0 and ctx["baseline_discounts"] == {"GWS-BS": 20.0}
    by_id = {r["sku_id"]: r for r in ctx["suggested"]}
    assert by_id["GWS-BS"]["quantity"] == 500 and by_id["GWS-BS"]["discount"] == 20.0
    assert by_id["GWS-BP"]["quantity"] == 50 and by_id["GWS-BP"]["discount"] is None


def test_context_flags_open_baseline_conflicts():
    s, _ = make_state()
    s.add_checkpoint(CheckpointType.BASELINE_CONFLICTS, "Confirm baseline conflicts")
    assert pricing_confirm_context(s)["baseline_conflicts_open"] is True


def test_queue_item_carries_the_context_only_while_open():
    s, cp_id = make_state()
    assert queue_item(s)["pricing_confirm"]["years"] == 1
    apply_checkpoint_decision(s, cp_id, decision())
    assert queue_item(s)["pricing_confirm"] is None


# ── decision: what gets stored ───────────────────────────────────────────────

def test_confirmation_is_recorded_on_the_case_and_the_checkpoint():
    s, cp_id = make_state()
    cp = apply_checkpoint_decision(
        s, cp_id, decision(confirmed_with="  Sales@X.com ", notes=" Agreed on chat 12 Mar ", method="email"),
        "a@x.com",
    )
    record = s.case.metadata["confirmed_pricing"]
    assert record == {
        "skus": [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500,
                  "discount": 20.0, "year_discounts": [20.0]}],
        "confirmed_with": "Sales@X.com", "method": "email", "notes": "Agreed on chat 12 Mar",
    }
    assert cp.decision == record and cp.resolved_by == "a@x.com" and not cp.is_open
    assert s.audit_trail[-1].action == "checkpoint_resolved"


def test_multi_year_confirmation_stores_every_year():
    s, cp_id = make_state(months=24)
    apply_checkpoint_decision(s, cp_id, decision(skus=[
        {"sku_id": "GWS-BS", "quantity": 10, "discounts": [20, 25.5]}]))
    (row,) = s.case.metadata["confirmed_pricing"]["skus"]
    assert row["year_discounts"] == [20.0, 25.5] and row["discount"] == 20.0
    assert row["sku_name"] == "GWS-BS"  # blank name falls back to the SKU ID


# ── decision: validation ─────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "over, message",
    [
        ({"confirmed": False}, "Confirm that you checked"),
        ({"confirmed": "yes"}, "Confirm that you checked"),
        ({"confirmed_with": ""}, "sales specialist's email"),
        ({"confirmed_with": "not-an-email"}, "sales specialist's email"),
        ({"method": "telepathy"}, "Say how it was confirmed"),
        ({"method": ""}, "Say how it was confirmed"),
        ({"notes": "x" * 2001}, "Notes are too long"),
        ({"skus": []}, "at least one SKU"),
        ({"skus": None}, "at least one SKU"),
        ({"skus": ["junk"]}, "invalid entry"),
        ({"skus": [{"sku_id": " ", "quantity": 1, "discounts": [0]}]}, "SKU ID is required"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": [0]}] * 2}, "more than once"),
        ({"skus": [{"sku_id": "A", "quantity": 0, "discounts": [0]}]}, "quantity must be a whole number"),
        ({"skus": [{"sku_id": "A", "quantity": 1.5, "discounts": [0]}]}, "quantity must be a whole number"),
        ({"skus": [{"sku_id": "A", "quantity": "5", "discounts": [0]}]}, "quantity must be a whole number"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": []}]}, "enter 1 yearly discount"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": [0, 5]}]}, "enter 1 yearly discount"),
        ({"skus": [{"sku_id": "A", "quantity": 1}]}, "enter 1 yearly discount"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": [101]}]}, "discount must be at least 0"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": [-1]}]}, "discount must be at least 0"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": ["20"]}]}, "discount must be a number"),
        ({"skus": [{"sku_id": "A", "quantity": 1, "discounts": [None]}]}, "discount must be a number"),
    ],
)
def test_invalid_confirmation_stores_nothing(over, message):
    s, cp_id = make_state()
    with pytest.raises(ValueError, match=message):
        apply_checkpoint_decision(s, cp_id, decision(**over))
    assert "confirmed_pricing" not in s.case.metadata
    assert s.find_checkpoint(cp_id).is_open and s.audit_trail == []


def test_yearly_discounts_must_match_the_contract_term():
    s, cp_id = make_state(months=24)
    with pytest.raises(ValueError, match="enter 2 yearly discount.* 24-month term"):
        apply_checkpoint_decision(s, cp_id, decision())  # one discount on a two-year term


# ── hand-off to the Skyvine pricing screen ───────────────────────────────────

def test_confirmed_pricing_becomes_the_starting_point_for_skyvine_pricing():
    s, cp_id = make_state(months=24, docs=[order_doc()], discounts={"GWS-BS": 10.0})
    apply_checkpoint_decision(s, cp_id, decision(skus=[
        {"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 480, "discounts": [20, 25]}]))
    s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")

    by_id = {r["sku_id"]: r for r in pricing_context(s)["suggested"]}
    assert by_id["GWS-BS"]["quantity"] == 480                      # sales' figure beats the document's 500
    assert by_id["GWS-BS"]["year_discounts"] == [20.0, 25.0]
    assert by_id["GWS-BS"]["source"] == "pricing confirmed with sales"
    assert by_id["GWS-BP"]["source"] == "document order.pdf"       # unconfirmed SKUs still come from documents


def test_a_previous_skyvine_entry_still_beats_the_confirmation():
    s, cp_id = make_state()
    apply_checkpoint_decision(s, cp_id, decision())
    sky = s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")
    apply_checkpoint_decision(s, sky.id, {"skus": [
        {"sku_id": "GWS-BS", "quantity": 450, "list_price": 14.4, "discount": 22}]})
    s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")

    (row,) = pricing_context(s)["suggested"]
    assert row["source"] == "previous entry" and row["quantity"] == 450 and row["list_price"] == 14.4


def test_pricing_context_is_unchanged_without_a_confirmation():
    s, _ = make_state(docs=[order_doc()])
    s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")
    assert {r["sku_id"]: r["source"] for r in pricing_context(s)["suggested"]} == {
        "GWS-BS": "document order.pdf", "GWS-BP": "document order.pdf"}


# ── HTTP ─────────────────────────────────────────────────────────────────────

class FakeStore:
    def __init__(self, state):
        self.state, self.saved = state, 0

    async def load(self, case_id):
        return self.state.model_copy(deep=True)

    async def record_effect(self, state, key, value):
        state.effects[key] = value

    async def save(self, state):
        self.state, self.saved = state, self.saved + 1

    async def list_with_pending(self):
        return [self.state]


def test_endpoint_records_the_confirmation_and_reruns_the_case():
    s, cp_id = make_state()
    store, runs = FakeStore(s), []

    async def run(case_id):
        runs.append(case_id)

    app = FastAPI()
    app.include_router(build_router(store, run_case=run))
    c = TestClient(app)

    bad = c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": decision(method="smoke signals")})
    assert bad.status_code == 422 and store.saved == 0 and runs == []

    ok = c.post(f"/cases/c1/checkpoints/{cp_id}/resolve",
                json={"decision": decision(), "analyst_email": "a@x.com"})
    assert ok.status_code == 200 and runs == ["c1"]
    assert store.state.case.metadata["confirmed_pricing"]["confirmed_with"] == "sales@x.com"
    assert store.state.has_resolved(CheckpointType.PRICING_CONFIRM)
