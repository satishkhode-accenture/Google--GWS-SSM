"""Skyvine-pricing checkpoint: suggestions, decision validation and what the quote stage receives."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import Document, PriorContractData, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import apply_checkpoint_decision, build_router, pricing_context, queue_item


def make_state(*, months: int | None = None, docs=None, discounts=None) -> tuple[RenewalState, str]:
    s = RenewalState(
        case_id="c1",
        stage=RenewalStage.QUOTE,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
    )
    if months is not None or discounts:
        s.prior_contract = PriorContractData(
            domain="acme.com",
            subscription_id="SUB-1",
            partner_margin=5.0,
            discounts=discounts or {},
            contract_start=datetime(2025, 1, 1) if months else None,
            contract_end=datetime(2025 + months // 12, 1, 1) if months else None,
        )
    s.case.documents = docs or []
    cp = s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")
    return s, cp.id


def row(**over):
    base = {"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500,
            "list_price": 14.4, "discount": 20}
    return {**base, **over}


def decide(s, cp_id, rows, **extra):
    return apply_checkpoint_decision(s, cp_id, {"skus": rows, **extra}, "a@x.com")


# ── term ─────────────────────────────────────────────────────────────────────

def test_term_months_follows_the_quote_builder_rule():
    mk = lambda a, b: PriorContractData(domain="x", contract_start=a, contract_end=b)  # noqa: E731
    assert mk(None, None).term_months == 12
    assert mk(datetime(2025, 1, 1), datetime(2025, 6, 1)).term_months == 12  # never below 12
    assert mk(datetime(2025, 1, 1), datetime(2027, 1, 1)).term_months == 24
    assert mk(datetime(2025, 1, 1), datetime(2028, 1, 1)).term_months == 36


# ── context / suggestions ────────────────────────────────────────────────────

def test_context_defaults_without_a_baseline():
    s, _ = make_state()
    ctx = pricing_context(s)
    assert ctx["term_months"] == 12 and ctx["years"] == 1 and ctx["suggested"] == []
    assert ctx["partner_margin"] is None and ctx["sent_back_note"] is None


def test_context_suggests_skus_from_documents_with_baseline_discounts():
    doc = Document(
        doc_id="order.pdf", doc_type="order_form",
        extracted_fields={"skus": [
            {"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500},
            {"sku_id": "GWS-BS", "sku_name": "dup", "quantity": 1},   # duplicate ignored
            {"sku_id": "GWS-BP", "quantity": "50"},                   # numeric string accepted
            {"sku_id": "", "quantity": 3}, {"quantity": 3}, "junk", {"sku_id": "X", "quantity": -4},
        ]},
    )
    s, _ = make_state(months=24, docs=[doc], discounts={"GWS-BS": 20.0})
    ctx = pricing_context(s)

    assert ctx["years"] == 2 and ctx["partner_margin"] == 5.0 and ctx["current_contract_id"] == "SUB-1"
    by_id = {r["sku_id"]: r for r in ctx["suggested"]}
    assert set(by_id) == {"GWS-BS", "GWS-BP", "X"}
    assert by_id["GWS-BS"]["quantity"] == 500 and by_id["GWS-BS"]["discount"] == 20.0
    assert by_id["GWS-BS"]["source"] == "document order.pdf"
    assert by_id["GWS-BP"]["quantity"] == 50 and by_id["GWS-BP"]["discount"] is None
    assert by_id["X"]["quantity"] is None  # unusable quantity left for the analyst to fill


def test_context_ignores_malformed_document_data():
    doc = Document(doc_id="d.pdf", doc_type="supporting", extracted_fields={"skus": "five of them"})
    s, _ = make_state(docs=[doc])
    assert pricing_context(s)["suggested"] == []


def test_context_prefers_previous_entry_and_shows_the_send_back_note():
    s, cp_id = make_state(months=24)
    decide(s, cp_id, [row(year_discounts=[20, 25])])
    s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review quote")
    qr = s.open_checkpoints(CheckpointType.QUOTE_REVIEW)[0]
    s.quote = None
    s.resolve_checkpoint(qr, "a@x.com", {"action": "send_back", "note": "Year 2 discount is wrong"})
    s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")

    ctx = pricing_context(s)
    (r,) = ctx["suggested"]
    assert r["source"] == "previous entry"
    assert r["year_discounts"] == [20.0, 25.0]  # back to plain numbers for the screen
    assert r["list_price"] == 14.4
    assert ctx["sent_back_note"] == "Year 2 discount is wrong"


def test_queue_item_includes_pricing_only_while_the_checkpoint_is_open():
    s, cp_id = make_state()
    assert queue_item(s)["pricing"]["years"] == 1
    decide(s, cp_id, [row()])
    assert queue_item(s)["pricing"] is None


# ── decision: what gets stored ───────────────────────────────────────────────

def test_single_year_pricing_is_stored_in_the_shape_the_quote_stage_reads():
    s, cp_id = make_state()
    cp = decide(s, cp_id, [row(sku_name="  "), row(sku_id="GWS-BP", quantity=50, list_price=21.6, discount=0)],
                approval_ref="  SV-1234 ")

    approved = s.case.metadata["approved_skus"]
    assert approved[0] == {"sku_id": "GWS-BS", "sku_name": "GWS-BS", "quantity": 500,
                           "list_price": 14.4, "discount": 20.0}  # blank name -> SKU ID
    assert "year_discounts" not in approved[0]  # an empty list would give the builder zero ramps
    assert s.case.metadata["list_prices"] == {"GWS-BS": 14.4, "GWS-BP": 21.6}
    assert s.case.metadata["skyvine_approval_ref"] == "SV-1234"
    assert cp.decision["skus"] == approved and cp.decision["approval_ref"] == "SV-1234"
    assert not cp.is_open and s.audit_trail[-1].action == "checkpoint_resolved"


def test_multi_year_term_needs_one_discount_per_year_in_builder_shape():
    s, cp_id = make_state(months=24)
    decide(s, cp_id, [row(discount=None, year_discounts=[20, 25.5])])

    (line,) = s.case.metadata["approved_skus"]
    assert line["year_discounts"] == [{"discount": 20.0}, {"discount": 25.5}]
    assert line["discount"] == 20.0  # year-1 discount doubles as the line discount


def test_year_discounts_accept_the_stored_builder_shape():
    s, cp_id = make_state(months=24)
    decide(s, cp_id, [row(year_discounts=[{"discount": 10}, {"discount": 12}])])
    assert s.case.metadata["approved_skus"][0]["discount"] == 10.0


def test_without_approval_ref_nothing_is_recorded_for_it():
    s, cp_id = make_state()
    decide(s, cp_id, [row()])
    assert "skyvine_approval_ref" not in s.case.metadata


# ── decision: validation ─────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "rows, message",
    [
        ([], "at least one SKU"),
        (None, "at least one SKU"),
        (["junk"], "invalid entry"),
        ([row(sku_id="  ")], "SKU ID is required"),
        ([row(), row()], "more than once"),
        ([row(quantity=0)], "quantity must be a whole number"),
        ([row(quantity=2.5)], "quantity must be a whole number"),
        ([row(quantity="500")], "quantity must be a whole number"),
        ([row(quantity=True)], "quantity must be a whole number"),
        ([row(list_price=0)], "list price must be greater than 0"),
        ([row(list_price=-1)], "list price must be greater than 0"),
        ([row(list_price="14.4")], "list price must be a number"),
        ([row(list_price=float("nan"))], "list price must be a number"),
        ([row(discount=-1)], "discount must be at least 0 and at most 100"),
        ([row(discount=100.5)], "discount must be at least 0 and at most 100"),
        ([row(discount=None)], "discount must be a number"),
        ([row(discount="20")], "discount must be a number"),
        ([row(discount=True)], "discount must be a number"),
    ],
)
def test_invalid_pricing_stores_nothing(rows, message):
    s, cp_id = make_state()
    with pytest.raises(ValueError, match=message):
        apply_checkpoint_decision(s, cp_id, {"skus": rows})
    assert "approved_skus" not in s.case.metadata and "list_prices" not in s.case.metadata
    assert s.find_checkpoint(cp_id).is_open and s.audit_trail == []


def test_term_length_must_match_yearly_discounts():
    s, cp_id = make_state(months=24)
    with pytest.raises(ValueError, match="enter 2 yearly discounts to match the 24-month term"):
        decide(s, cp_id, [row()])  # single discount on a 2-year term
    with pytest.raises(ValueError, match="enter 2 yearly discount"):
        decide(s, cp_id, [row(year_discounts=[20])])
    with pytest.raises(ValueError, match="discount must be at least 0"):
        decide(s, cp_id, [row(year_discounts=[20, 120])])

    one_year, cp2 = make_state()
    with pytest.raises(ValueError, match="enter 1 yearly discount"):
        decide(one_year, cp2, [row(year_discounts=[20, 25])])


def test_one_bad_row_rejects_the_whole_submission():
    s, cp_id = make_state()
    with pytest.raises(ValueError, match="GWS-BP: quantity"):
        decide(s, cp_id, [row(), row(sku_id="GWS-BP", quantity=0)])
    assert "approved_skus" not in s.case.metadata


def test_approval_ref_length_is_limited():
    s, cp_id = make_state()
    with pytest.raises(ValueError, match="too long"):
        decide(s, cp_id, [row()], approval_ref="x" * 201)


# ── HTTP ─────────────────────────────────────────────────────────────────────

class FakeStore:
    def __init__(self, state: RenewalState) -> None:
        self.state, self.saved = state, 0

    async def load(self, case_id):
        return self.state.model_copy(deep=True)

    async def record_effect(self, state, key, value):
        state.effects[key] = value

    async def save(self, state):
        self.state, self.saved = state, self.saved + 1

    async def list_with_pending(self):
        return [self.state]


def test_endpoint_saves_pricing_and_reruns_the_case_so_the_quote_gets_built():
    s, cp_id = make_state()
    store, runs = FakeStore(s), []

    async def run(case_id):
        runs.append(case_id)

    app = FastAPI()
    app.include_router(build_router(store, run_case=run))
    c = TestClient(app)

    bad = c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": {"skus": [row(list_price=0)]}})
    assert bad.status_code == 422 and store.saved == 0 and runs == []

    ok = c.post(
        f"/cases/c1/checkpoints/{cp_id}/resolve",
        json={"decision": {"skus": [row()]}, "analyst_email": "a@x.com"},
    )
    assert ok.status_code == 200 and runs == ["c1"]
    assert store.state.case.metadata["approved_skus"][0]["sku_id"] == "GWS-BS"
