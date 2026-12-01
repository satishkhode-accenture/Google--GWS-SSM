"""Baseline-conflicts checkpoint: conflict parsing, the baseline view and confirming/correcting it."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import Channel, PriorContractData, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import (
    apply_checkpoint_decision,
    baseline_view,
    build_router,
    parse_conflict,
    pricing_context,
    queue_item,
)

CONFLICTS = [
    "contract_end: Admin says 2024-12-31, Oreo says 2025-01-15",
    "partner_margin: Oreo says 10%, Cloud Orders Reporting says 12%.",
    "The sources disagree about who the reseller is",
]


def make_state(conflicts=None) -> tuple[RenewalState, str]:
    s = RenewalState(
        case_id="c1",
        stage=RenewalStage.PRICING,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
    )
    s.prior_contract = PriorContractData(
        domain="acme.com",
        subscription_id="SUB-1",
        plan="Business Standard",
        channel=Channel.DIRECT,
        contract_start=datetime(2024, 1, 1),
        contract_end=datetime(2024, 12, 31),
        billing_frequency="annual",
        partner_margin=10.0,
        discounts={"GWS-BS": 20.0},
        source_conflicts=list(CONFLICTS if conflicts is None else conflicts),
        sources=["google_admin", "oreo", "cloud_orders_reporting"],
    )
    s.case.prior_contract = s.prior_contract
    cp = s.add_checkpoint(CheckpointType.BASELINE_CONFLICTS, "Confirm baseline conflicts (3)")
    return s, cp.id


def confirm(s, cp_id, **fields):
    return apply_checkpoint_decision(s, cp_id, {"baseline": fields}, "a@x.com")


# ── conflict parsing ─────────────────────────────────────────────────────────

def test_parse_conflict_extracts_one_click_options():
    c = parse_conflict(CONFLICTS[0])
    assert c["field"] == "contract_end"
    assert c["options"] == [
        {"source": "Admin", "value": "2024-12-31"},
        {"source": "Oreo", "value": "2025-01-15"},
    ]


def test_parse_conflict_strips_trailing_full_stop_and_keeps_multiword_sources():
    c = parse_conflict(CONFLICTS[1])
    assert c["field"] == "partner_margin"
    assert c["options"][1] == {"source": "Cloud Orders Reporting", "value": "12%"}


@pytest.mark.parametrize(
    "text",
    [
        "The sources disagree about who the reseller is",       # free prose
        "unknown_field: Admin says a, Oreo says b",              # not a baseline field
        "plan: only Admin says Standard",                        # one source isn't a choice
        "",
    ],
)
def test_unparseable_conflicts_are_shown_without_options(text):
    c = parse_conflict(text)
    assert c["text"] == text and c["options"] == []


# ── view ─────────────────────────────────────────────────────────────────────

def test_baseline_view_flattens_the_baseline():
    s, _ = make_state()
    v = baseline_view(s)
    assert v["domain"] == "acme.com" and v["term_months"] == 12
    assert v["sources"] == ["google_admin", "oreo", "cloud_orders_reporting"]
    f = v["fields"]
    assert f["contract_start"] == "2024-01-01" and f["contract_end"] == "2024-12-31"
    assert f["channel"] == "direct" and f["partner_margin"] == 10.0 and f["discounts"] == {"GWS-BS": 20.0}
    assert [c["field"] for c in v["conflicts"]] == ["contract_end", "partner_margin", None]


def test_baseline_view_without_a_baseline():
    s, _ = make_state()
    s.prior_contract = None
    assert baseline_view(s) is None


def test_queue_item_carries_the_baseline_only_while_the_checkpoint_is_open():
    s, cp_id = make_state()
    assert queue_item(s)["baseline"]["fields"]["plan"] == "Business Standard"
    confirm(s, cp_id, plan="Business Standard")
    assert queue_item(s)["baseline"] is None


# ── confirming ───────────────────────────────────────────────────────────────

def test_confirming_corrections_updates_the_baseline_everywhere_and_clears_conflicts():
    s, cp_id = make_state()
    cp = confirm(s, cp_id, contract_end="2025-01-15", partner_margin=12, channel="reseller",
                 plan="  Business Plus ", discounts={" GWS-BS ": 25, "GWS-BP": 10.5})

    for b in (s.prior_contract, s.case.prior_contract):  # both copies are persisted separately
        assert b.contract_end == datetime(2025, 1, 15)
        assert b.contract_start == datetime(2024, 1, 1)         # untouched fields survive
        assert b.partner_margin == 12.0 and b.channel == Channel.RESELLER
        assert b.plan == "Business Plus"
        assert b.discounts == {"GWS-BS": 25.0, "GWS-BP": 10.5}
        assert b.source_conflicts == []
        assert b.sources == ["google_admin", "oreo", "cloud_orders_reporting"]
    assert not cp.is_open
    assert cp.decision["resolved_conflicts"] == CONFLICTS     # the audit record keeps what was disputed
    assert cp.decision["baseline"]["contract_end"] == "2025-01-15T00:00:00"
    assert cp.decision["baseline"]["channel"] == "reseller"


def test_corrected_dates_change_the_term_the_pricing_screen_uses():
    s, cp_id = make_state()
    assert s.prior_contract.term_months == 12
    confirm(s, cp_id, contract_start="2024-01-01", contract_end="2026-01-01")
    assert s.prior_contract.term_months == 24


def test_confirming_as_shown_just_clears_the_conflicts():
    s, cp_id = make_state()
    before = s.prior_contract.model_dump(exclude={"source_conflicts"})
    confirm(s, cp_id, plan="Business Standard", contract_end="2024-12-31")
    assert s.prior_contract.model_dump(exclude={"source_conflicts"}) == before
    assert s.prior_contract.source_conflicts == []


def test_blank_optional_fields_become_none():
    s, cp_id = make_state()
    confirm(s, cp_id, plan="  ", partner_margin="", channel="", contract_end=None, off_domain_email="")
    b = s.prior_contract
    assert (b.plan, b.partner_margin, b.channel, b.contract_end, b.off_domain_email) == (None,) * 5


@pytest.mark.parametrize(
    "fields, message",
    [
        ({}, "Send the baseline values"),
        ({"domain": "evil.com"}, "Not editable: domain"),
        ({"source_conflicts": []}, "Not editable: source_conflicts"),
        ({"sources": ["x"]}, "Not editable: sources"),
        ({"channel": "wholesale"}, "Channel must be one of"),
        ({"contract_end": "next year"}, "Contract end must be a date"),
        ({"contract_start": "2025-13-45"}, "Contract start must be a date"),
        ({"contract_start": "2025-01-01", "contract_end": "2024-06-01"}, "end must be after"),
        ({"contract_end": "2024-01-01"}, "end must be after"),   # equals the existing start
        ({"partner_margin": 101}, "Partner margin"),
        ({"partner_margin": -1}, "Partner margin"),
        ({"partner_margin": "ten"}, "Partner margin"),
        ({"partner_margin": True}, "Partner margin"),
        ({"off_domain_email": "not-an-email"}, "not a valid email"),
        ({"plan": 5}, "Plan must be text"),
        ({"plan": "x" * 201}, "too long"),
        ({"discounts": [1, 2]}, "SKU → percentage map"),
        ({"discounts": {"": 10}}, "needs a SKU ID"),
        ({"discounts": {"GWS-BS": 120}}, "GWS-BS: discount must be"),
        ({"discounts": {"GWS-BS": "20"}}, "GWS-BS: discount must be a number"),
    ],
)
def test_invalid_baseline_changes_nothing(fields, message):
    s, cp_id = make_state()
    original = s.prior_contract.model_copy(deep=True)
    with pytest.raises(ValueError, match=message):
        apply_checkpoint_decision(s, cp_id, {"baseline": fields} if fields != {} else {})
    assert s.prior_contract == original
    assert s.find_checkpoint(cp_id).is_open and s.audit_trail == []


def test_cannot_confirm_without_a_baseline():
    s, cp_id = make_state()
    s.prior_contract = None
    with pytest.raises(ValueError, match="no baseline"):
        confirm(s, cp_id, plan="x")


def test_a_valid_edit_alongside_an_invalid_one_applies_neither():
    s, cp_id = make_state()
    with pytest.raises(ValueError):
        confirm(s, cp_id, plan="New plan", partner_margin=500)
    assert s.prior_contract.plan == "Business Standard"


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


def test_endpoint_confirms_the_baseline_and_reruns_the_case():
    s, cp_id = make_state()
    store, runs = FakeStore(s), []

    async def run(case_id):
        runs.append(case_id)

    app = FastAPI()
    app.include_router(build_router(store, run_case=run))
    c = TestClient(app)

    bad = c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": {"baseline": {"partner_margin": 500}}})
    assert bad.status_code == 422 and store.saved == 0 and runs == []

    ok = c.post(
        f"/cases/c1/checkpoints/{cp_id}/resolve",
        json={"decision": {"baseline": {"contract_end": "2025-01-15"}}, "analyst_email": "a@x.com"},
    )
    assert ok.status_code == 200 and runs == ["c1"]
    saved = store.state
    assert saved.prior_contract.contract_end == datetime(2025, 1, 15)
    assert saved.prior_contract.source_conflicts == []
    # Survives the Firestore round trip (both copies serialised separately).
    again = RenewalState.model_validate(saved.model_dump(mode="json"))
    assert again.prior_contract.contract_end == datetime(2025, 1, 15)
    assert pricing_context(again)["term_months"] == 12
