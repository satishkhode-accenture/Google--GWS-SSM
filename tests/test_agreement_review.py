"""Agreement-review checkpoint: collecting the parties, reviewing the draft, and the other outcomes."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import RenewalQuote
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import agreement_context, apply_checkpoint_decision, build_router, queue_item

ENTITY = {"legal_entity_id": "LE1", "legal_entity_name": "Acme Inc", "contact_id": "C1",
          "contact_name": "Ann", "billing_account_id": "BA1", "ppid": "P1"}
PARTIES = {
    "bill_to": {"legal_entity_id": "LE1", "billing_account_id": "BA1"},
    "ship_to": {"legal_entity_id": "LE1"},
    "signer_id": "C9",
}


def make_state(key="parties_needed", *, stage=RenewalStage.AGREEMENT, entity=True, payload=None):
    s = RenewalState(
        case_id="c1", stage=stage,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme", quote_id="Q-1"),
        quote=RenewalQuote(quote_id="Q-1", opportunity_id="OPP-1", domain="acme.com", term_months=24,
                           total_value=70000.0),
    )
    if entity:
        s.case.metadata["entity_resolution"] = dict(ENTITY)
    cp = s.add_checkpoint(CheckpointType.AGREEMENT_REVIEW, f"Agreement: {key}", key=key, payload=payload or {})
    return s, cp.id


def decide(s, cp_id, **fields):
    return apply_checkpoint_decision(s, cp_id, fields, "a@x.com")


def confirm(**over):
    return {"action": "confirm", "confirmed": True, "confirmed_with": "sales@x.com", "method": "email", **over}


# ── context ──────────────────────────────────────────────────────────────────

def test_context_prefills_parties_from_the_chosen_entity():
    s, _ = make_state()
    ctx = agreement_context(s)
    expected = {"legal_entity_id": "LE1", "legal_entity_name": "Acme Inc",
                "billing_account_id": "BA1", "contact_id": "C1"}  # only the fields a party has
    assert ctx["prefill"] == {"bill_to": expected, "ship_to": expected, "signer_id": "C1"}
    assert ctx["term_months"] == 24 and ctx["total_value"] == 70000.0 and ctx["quote_id"] == "Q-1"
    assert ctx["parties"] == {"bill_to": {}, "ship_to": {}, "signer_id": ""}


def test_context_without_an_entity_or_quote():
    s, _ = make_state(entity=False)
    s.quote = None
    ctx = agreement_context(s)
    assert ctx["prefill"] == {"bill_to": {}, "ship_to": {}, "signer_id": ""}
    assert ctx["term_months"] == 12 and ctx["total_value"] is None


def test_context_shows_what_was_drafted_with():
    s, cp_id = make_state("drafted", stage=RenewalStage.CLOSE)
    s.agreement_draft_id = "AGR-1"
    s.case.metadata.update(PARTIES)
    ctx = agreement_context(s)
    assert ctx["agreement_id"] == "AGR-1" and ctx["parties"]["signer_id"] == "C9"
    assert ctx["can_redraft"] is True


@pytest.mark.parametrize("stage, booking, provisioned, can", [
    (RenewalStage.AGREEMENT, None, None, True),
    (RenewalStage.CLOSE, None, None, True),
    (RenewalStage.CLOSE, "ORD-1", None, False),
    (RenewalStage.CLOSE, None, True, False),
    (RenewalStage.DONE, None, None, False),
    (RenewalStage.APPROVAL, None, None, False),
])
def test_can_redraft_only_before_booking(stage, booking, provisioned, can):
    s, _ = make_state("drafted", stage=stage)
    s.booking_order_id, s.provisioning_ok = booking, provisioned
    assert agreement_context(s)["can_redraft"] is can


def test_queue_item_carries_the_context_only_while_open():
    s, cp_id = make_state()
    assert queue_item(s)["agreement"]["quote_id"] == "Q-1"
    decide(s, cp_id, **PARTIES)
    assert queue_item(s)["agreement"] is None


# ── parties_needed ───────────────────────────────────────────────────────────

def test_parties_are_stored_where_the_drafter_reads_them():
    s, cp_id = make_state()
    cp = decide(s, cp_id, bill_to={**PARTIES["bill_to"], "legal_entity_name": " Acme Inc ", "evil": "x"},
                ship_to=PARTIES["ship_to"], signer_id=" C9 ")

    meta = s.case.metadata
    assert meta["bill_to"] == {"legal_entity_id": "LE1", "legal_entity_name": "Acme Inc", "billing_account_id": "BA1"}
    assert meta["ship_to"] == {"legal_entity_id": "LE1"}
    assert meta["signer_id"] == "C9"
    assert cp.decision["custom_terms"] is False and not cp.is_open
    assert "custom_terms" not in meta["bill_to"]


def test_custom_terms_flag_is_set_where_the_drafter_checks_it():
    s, cp_id = make_state()
    decide(s, cp_id, **PARTIES, custom_terms=True)
    assert s.case.metadata["bill_to"]["custom_terms"] is True


@pytest.mark.parametrize("over, message", [
    ({"bill_to": None}, "Bill-to is required"),
    ({"bill_to": "LE1"}, "Bill-to is required"),
    ({"bill_to": {"legal_entity_id": "LE1"}}, "Bill-to: billing_account_id required"),
    ({"bill_to": {"billing_account_id": "BA1"}}, "Bill-to: legal_entity_id required"),
    ({"bill_to": {"legal_entity_id": " ", "billing_account_id": "BA1"}}, "legal_entity_id required"),
    ({"ship_to": None}, "Ship-to is required"),
    ({"ship_to": {"legal_entity_name": "Acme"}}, "Ship-to: legal_entity_id required"),
    ({"signer_id": ""}, "Signer is required"),
    ({"signer_id": None}, "Signer is required"),
    ({"signer_id": True}, "Signer is required"),
])
def test_incomplete_parties_store_nothing(over, message):
    s, cp_id = make_state()
    with pytest.raises(ValueError, match=message):
        decide(s, cp_id, **{**PARTIES, **over})
    assert not {"bill_to", "ship_to", "signer_id"} & set(s.case.metadata)
    assert s.find_checkpoint(cp_id).is_open and s.audit_trail == []


def test_entering_parties_again_forgets_the_previous_attempt():
    s, cp_id = make_state()
    s.case.metadata["agreement_previous_parties"] = {"bill_to": {"legal_entity_id": "OLD"}}
    decide(s, cp_id, **PARTIES)
    assert "agreement_previous_parties" not in s.case.metadata


# ── drafted: confirm ─────────────────────────────────────────────────────────

def test_confirming_the_draft_is_recorded_without_moving_the_case():
    s, cp_id = make_state("drafted", stage=RenewalStage.CLOSE)
    s.agreement_draft_id = "AGR-1"
    cp = decide(s, cp_id, **confirm(notes=" Customer happy "))

    assert s.case.metadata["agreement_confirmation"] == {
        "agreement_id": "AGR-1", "confirmed_with": "sales@x.com", "method": "email", "notes": "Customer happy"}
    assert cp.decision["action"] == "confirm" and not cp.is_open
    assert s.stage == RenewalStage.CLOSE and s.agreement_draft_id == "AGR-1"


@pytest.mark.parametrize("over, message", [
    ({"confirmed": False}, "checked with the customer"),
    ({"confirmed_with": "nope"}, "email of the person"),
    ({"method": "osmosis"}, "Say how it was confirmed"),
    ({"notes": "x" * 2001}, "too long"),
])
def test_invalid_confirmation_changes_nothing(over, message):
    s, cp_id = make_state("drafted", stage=RenewalStage.CLOSE)
    with pytest.raises(ValueError, match=message):
        decide(s, cp_id, **confirm(**over))
    assert "agreement_confirmation" not in s.case.metadata and s.find_checkpoint(cp_id).is_open


# ── drafted: redraft ─────────────────────────────────────────────────────────

def test_redraft_goes_back_to_collecting_the_parties_with_the_old_ones_prefilled():
    s, cp_id = make_state("drafted", stage=RenewalStage.CLOSE)
    s.agreement_draft_id = "AGR-1"
    s.case.metadata.update(PARTIES)

    cp = decide(s, cp_id, action="redraft", note=" Wrong bill-to ")

    assert s.stage == RenewalStage.AGREEMENT and s.agreement_draft_id is None
    assert not {"bill_to", "ship_to", "signer_id"} & set(s.case.metadata)
    assert cp.decision == {"action": "redraft", "note": "Wrong bill-to"}
    # What was wrong is remembered, so the analyst corrects it instead of retyping everything.
    s.add_checkpoint(CheckpointType.AGREEMENT_REVIEW, "parties", key="parties_needed")
    ctx = agreement_context(s)
    assert ctx["prefill"]["bill_to"] == PARTIES["bill_to"] and ctx["prefill"]["signer_id"] == "C9"
    assert ctx["redraft_note"] == "Wrong bill-to"


def test_redraft_needs_a_note_and_is_refused_once_booked():
    s, cp_id = make_state("drafted", stage=RenewalStage.CLOSE)
    with pytest.raises(ValueError, match="what is wrong"):
        decide(s, cp_id, action="redraft", note="  ")
    s.booking_order_id = "ORD-1"
    with pytest.raises(ValueError, match="already moved past drafting"):
        decide(s, cp_id, action="redraft", note="Wrong")
    assert s.stage == RenewalStage.CLOSE and s.find_checkpoint(cp_id).is_open


def test_unknown_drafted_action_is_rejected():
    s, cp_id = make_state("drafted", stage=RenewalStage.CLOSE)
    for bad in ({}, {"action": "approve"}):
        with pytest.raises(ValueError, match="action must be"):
            decide(s, cp_id, **bad)


# ── acknowledgements ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", ["custom_terms", "partner_notified", ""])
def test_other_outcomes_are_acknowledged(key):
    s, cp_id = make_state(key, stage=RenewalStage.CLOSE)
    with pytest.raises(ValueError, match="Tick the box"):
        decide(s, cp_id, note="x")
    cp = decide(s, cp_id, acknowledged=True, note=" DSS ticket b/123 ")
    assert cp.decision == {"acknowledged": True, "note": "DSS ticket b/123"} and not cp.is_open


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


def test_endpoint_saves_the_parties_and_reruns_the_case_so_it_drafts():
    s, cp_id = make_state()
    store, runs = FakeStore(s), []

    async def run(case_id):
        runs.append(case_id)

    app = FastAPI()
    app.include_router(build_router(store, run_case=run))
    c = TestClient(app)

    bad = c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": {**PARTIES, "signer_id": ""}})
    assert bad.status_code == 422 and store.saved == 0 and runs == []

    ok = c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": PARTIES, "analyst_email": "a@x.com"})
    assert ok.status_code == 200 and runs == ["c1"]
    assert store.state.case.metadata["signer_id"] == "C9"
