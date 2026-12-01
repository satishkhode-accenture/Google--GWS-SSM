"""Quote-review checkpoint: view, decisions, Vector submission and the orchestrator side."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import CaseStatus, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import QuoteLine, RenewalQuote, SkuRamp
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import apply_checkpoint_decision, build_router, queue_item, quote_view

REASON = "Renewal of 500 Business Standard seats for Acme, 12 months, 20% discount."
ISSUES = [
    {"code": "MISSING_ENTITLEMENT", "message": "SKU GWS-BS has no entitlement attached.", "route": "cpq_bug"},
    {"code": "PARTNER_MARGIN", "message": "Partner margin 10% requires deal_room approval.", "route": "deal_room"},
]


def make_quote(quote_id: str | None = "Q-1") -> RenewalQuote:
    return RenewalQuote(
        quote_id=quote_id,
        opportunity_id="OPP-1",
        domain="acme.com",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        legal_entity_id="LE1",
        legal_entity_name="Acme Inc",
        billing_account_id="B1",
        contact_id="C1",
        partner_margin=10.0,
        total_value=24000.0,
        lines=[
            QuoteLine(
                sku_id="GWS-BS", sku_name="Business Standard", quantity=500, list_price=60.0,
                discount=20.0, net_price=48.0, entitlement_id=None,
                ramps=[SkuRamp(year=1, quantity=500, discount=20.0, net_price=48.0, total_value=288000.0)],
            )
        ],
    )


def review_state(*, shadow=False, quote_id="Q-1", issues=None, with_quote=True) -> tuple[RenewalState, str]:
    s = RenewalState(
        case_id="c1",
        stage=RenewalStage.QUOTE,
        shadow_mode=shadow,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
        quote=make_quote(quote_id) if with_quote else None,
    )
    s.case.metadata["approved_skus"] = [{"sku_id": "GWS-BS", "quantity": 500}]
    cp = s.add_checkpoint(
        CheckpointType.QUOTE_REVIEW,
        "Review and submit the quote in Vector.",
        payload={"issues": ISSUES if issues is None else issues, "approval_reason": REASON},
    )
    return s, cp.id


def approve(**over):
    return {"action": "approve", "approval_reason": REASON, "acknowledged_issues": True, **over}


# ── view ─────────────────────────────────────────────────────────────────────

def test_quote_view_flattens_the_quote():
    s, _ = review_state()
    v = quote_view(s)
    assert v["quote_id"] == "Q-1" and v["start_date"] == "2026-01-01" and v["end_date"] == "2026-12-31"
    assert v["legal_entity_name"] == "Acme Inc" and v["total_value"] == 24000.0
    (line,) = v["lines"]
    assert line["sku_id"] == "GWS-BS" and line["entitlement_id"] is None
    assert line["ramps"][0]["year"] == 1 and line["ramps"][0]["total_value"] == 288000.0


def test_queue_item_carries_quote_and_mode():
    s, _ = review_state(shadow=True)
    item = queue_item(s)
    assert item["shadow_mode"] is True and item["quote"]["domain"] == "acme.com"
    assert item["checkpoints"][0]["payload"]["issues"] == ISSUES


def test_queue_item_without_a_quote():
    s, _ = review_state(with_quote=False)
    assert queue_item(s)["quote"] is None


# ── approve ──────────────────────────────────────────────────────────────────

def test_approve_records_reason_moves_to_approval_and_flags_submission():
    s, cp_id = review_state()
    cp = apply_checkpoint_decision(s, cp_id, approve(approval_reason="  Edited reason.  "), "a@x.com")

    assert s.approval_reason_text == "Edited reason."
    assert s.case.quote_id == "Q-1"
    assert s.case.status == CaseStatus.QUOTE_SUBMITTED
    assert s.stage == RenewalStage.APPROVAL
    assert cp.decision == {
        "action": "approve", "approval_reason": "Edited reason.", "acknowledged_issues": True,
        "will_submit": True, "submitted": False,
    }
    assert not cp.is_open


def test_approve_in_shadow_mode_does_not_flag_submission():
    s, cp_id = review_state(shadow=True, quote_id=None)
    cp = apply_checkpoint_decision(s, cp_id, approve())

    assert cp.decision["will_submit"] is False
    assert s.stage == RenewalStage.APPROVAL  # otherwise the quote stage would re-ask forever
    assert s.case.quote_id is None
    assert s.case.status != CaseStatus.QUOTE_SUBMITTED


def test_approve_without_issues_needs_no_acknowledgement():
    s, cp_id = review_state(issues=[])
    apply_checkpoint_decision(s, cp_id, {"action": "approve", "approval_reason": REASON})
    assert s.stage == RenewalStage.APPROVAL


@pytest.mark.parametrize(
    "decision, message",
    [
        (approve(approval_reason=""), "approval reason"),
        (approve(approval_reason="   "), "approval reason"),
        (approve(approval_reason=None), "approval reason"),
        (approve(approval_reason="Seats: [MISSING]"), r"\[MISSING\]"),
        (approve(acknowledged_issues=False), "Acknowledge the 2 validation"),
        (approve(acknowledged_issues="yes"), "Acknowledge the 2 validation"),
        ({"action": "approve"}, "approval reason"),
        ({"action": "maybe"}, "action must be"),
        ({}, "action must be"),
    ],
)
def test_invalid_approvals_change_nothing(decision, message):
    s, cp_id = review_state()
    with pytest.raises(ValueError, match=message):
        apply_checkpoint_decision(s, cp_id, decision)
    assert s.stage == RenewalStage.QUOTE
    assert s.approval_reason_text is None and s.case.quote_id is None
    assert s.find_checkpoint(cp_id).is_open and s.audit_trail == []


def test_cannot_approve_without_a_quote():
    s, cp_id = review_state(with_quote=False)
    with pytest.raises(ValueError, match="no quote"):
        apply_checkpoint_decision(s, cp_id, approve())


def test_cannot_approve_for_submission_without_a_vector_quote_id():
    s, cp_id = review_state(shadow=False, quote_id=None)
    with pytest.raises(ValueError, match="no quote ID"):
        apply_checkpoint_decision(s, cp_id, approve())


# ── send back ────────────────────────────────────────────────────────────────

def test_send_back_discards_quote_and_pricing_so_the_case_asks_again():
    s, cp_id = review_state()
    cp = apply_checkpoint_decision(s, cp_id, {"action": "send_back", "note": " Wrong discount "}, "a@x.com")

    assert s.quote is None
    assert "approved_skus" not in s.case.metadata
    assert s.stage == RenewalStage.QUOTE
    assert cp.decision == {"action": "send_back", "note": "Wrong discount"}
    assert not cp.is_open


def test_send_back_needs_a_note():
    s, cp_id = review_state()
    with pytest.raises(ValueError, match="what needs to change"):
        apply_checkpoint_decision(s, cp_id, {"action": "send_back", "note": "  "})
    assert s.quote is not None and "approved_skus" in s.case.metadata


# ── HTTP: Vector submission ──────────────────────────────────────────────────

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


class Recorder:
    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self.fail = fail

    async def __call__(self, *args):
        self.calls.append(args)
        if self.fail:
            raise self.fail


def post(store, cp_id, decision, run=None, submit=None):
    app = FastAPI()
    app.include_router(build_router(store, run_case=run, submit_quote=submit))
    return TestClient(app).post(
        f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": decision, "analyst_email": "a@x.com"}
    )


def test_approval_submits_the_edited_reason_to_vector_then_saves_and_reruns():
    s, cp_id = review_state()
    store, submit, run = FakeStore(s), Recorder(), Recorder()

    res = post(store, cp_id, approve(approval_reason="Edited reason."), run=run, submit=submit)

    assert res.status_code == 200
    assert submit.calls == [("Q-1", "Edited reason.")]
    assert run.calls == [("c1",)]
    saved = store.state
    assert saved.stage == RenewalStage.APPROVAL and saved.case.status == CaseStatus.QUOTE_SUBMITTED
    assert saved.checkpoints[0].decision["submitted"] is True
    assert [a.action for a in saved.audit_trail][-2:] == ["checkpoint_resolved", "quote_submitted"]


def test_shadow_mode_approval_never_calls_vector():
    s, cp_id = review_state(shadow=True, quote_id=None)
    store, submit = FakeStore(s), Recorder()

    res = post(store, cp_id, approve(), submit=submit)

    assert res.status_code == 200 and submit.calls == []
    assert store.state.checkpoints[0].decision["submitted"] is False
    assert store.state.stage == RenewalStage.APPROVAL


def test_failed_vector_submission_leaves_the_case_untouched():
    s, cp_id = review_state()
    store, run = FakeStore(s), Recorder()

    res = post(store, cp_id, approve(), run=run, submit=Recorder(fail=RuntimeError("503 from vector")))

    assert res.status_code == 502
    assert "Nothing was changed" in res.json()["detail"]
    assert "503 from vector" not in res.json()["detail"]  # internals stay in the server log
    assert store.saved == 0 and run.calls == []
    assert store.state.stage == RenewalStage.QUOTE
    assert store.state.find_checkpoint(cp_id).is_open  # analyst can retry


def test_approval_without_a_configured_submitter_is_refused():
    s, cp_id = review_state()
    store = FakeStore(s)
    assert post(store, cp_id, approve(), submit=None).status_code == 503
    assert store.saved == 0


def test_send_back_does_not_call_vector():
    s, cp_id = review_state()
    submit = Recorder()
    res = post(FakeStore(s), cp_id, {"action": "send_back", "note": "Wrong discount"}, submit=submit)
    assert res.status_code == 200 and submit.calls == []
