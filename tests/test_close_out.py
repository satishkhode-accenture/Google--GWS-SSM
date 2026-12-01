"""Close-out checkpoint: the context, the decision, and posting the update to Google Chat."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import CaseStatus, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import RenewalQuote
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import apply_checkpoint_decision, build_router, close_out_context, queue_item

DRAFT = "Provisioning is complete: 500 licences are live on acme.com."


def make_state(*, shadow=False, chat="spaces/AAA") -> tuple[RenewalState, str]:
    s = RenewalState(
        case_id="c1",
        stage=RenewalStage.CLOSE,
        shadow_mode=shadow,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme", opportunity_id="OPP-1",
                         quote_id="Q-1", chat_space_id=chat, skyvine_request_id="SV-1"),
        quote=RenewalQuote(quote_id="Q-1", opportunity_id="OPP-1", domain="acme.com", term_months=24,
                           total_value=138240.0),
        provisioning_ok=True,
        booking_order_id="ORD-7",
        agreement_draft_id="AGR-1",
    )
    cp = s.add_checkpoint(CheckpointType.CLOSE_OUT, "Post close-out update and close the Vector case.",
                          payload={"draft_message": DRAFT})
    return s, cp.id


def done(**over):
    return {"post_method": "chat", "message": DRAFT, "vector_case_closed": True, **over}


def decide(s, cp_id, decision):
    return apply_checkpoint_decision(s, cp_id, decision, "a@x.com")


# ── context ──────────────────────────────────────────────────────────────────

def test_context_collects_the_case_ids_and_the_draft():
    s, _ = make_state()
    ctx = close_out_context(s)
    assert ctx == {
        "domain": "acme.com", "customer_name": "Acme", "opportunity_id": "OPP-1", "quote_id": "Q-1",
        "agreement_id": "AGR-1", "order_id": "ORD-7", "skyvine_request_id": "SV-1", "provisioning_ok": True,
        "term_months": 24, "total_value": 138240.0, "has_chat_space": True, "draft_message": DRAFT,
        "simulated": False,
    }


def test_context_without_a_quote_chat_space_or_draft():
    s, cp_id = make_state(chat=None)
    s.quote, s.checkpoints[0].payload = None, {}
    ctx = close_out_context(s)
    assert ctx["term_months"] is None and ctx["has_chat_space"] is False and ctx["draft_message"] == ""


def test_queue_item_carries_the_context_only_while_open():
    s, cp_id = make_state()
    assert queue_item(s)["close_out"]["order_id"] == "ORD-7"
    decide(s, cp_id, done())
    assert queue_item(s)["close_out"] is None


def test_the_case_stays_in_a_non_terminal_stage_while_it_waits():
    # Regression: the case used to be marked DONE at the same moment the task was raised, and the
    # review queue's Firestore query excludes DONE cases, so the task never appeared.
    s, _ = make_state()
    assert s.stage not in (RenewalStage.DONE, RenewalStage.ERROR)
    assert s.case.status != CaseStatus.CLOSED


# ── decision ─────────────────────────────────────────────────────────────────

def test_finishing_marks_the_case_done_and_closed():
    s, cp_id = make_state()
    cp = decide(s, cp_id, done(message="  Edited update.  ", notes=" Closed in Vector 14:05 "))

    assert s.stage == RenewalStage.DONE and s.case.status == CaseStatus.CLOSED
    assert cp.decision == {"post_method": "chat", "message": "Edited update.", "will_post": True,
                           "posted": False, "vector_case_closed": True, "notes": "Closed in Vector 14:05"}
    assert not cp.is_open and s.audit_trail[-1].action == "checkpoint_resolved"


def test_shadow_mode_never_posts():
    s, cp_id = make_state(shadow=True)
    assert decide(s, cp_id, done()).decision["will_post"] is False


def test_manual_and_none_do_not_post_or_keep_a_message():
    s, cp_id = make_state()
    cp = decide(s, cp_id, done(post_method="manual", message="ignored"))
    assert cp.decision["will_post"] is False and cp.decision["message"] == ""

    s2, cp2 = make_state()
    cp = decide(s2, cp2, done(post_method="none", message="", notes="Customer asked for no update"))
    assert cp.decision["will_post"] is False and s2.stage == RenewalStage.DONE


@pytest.mark.parametrize(
    "over, message",
    [
        ({"post_method": "carrier pigeon"}, "Say how the close-out update"),
        ({"post_method": ""}, "Say how the close-out update"),
        ({"message": ""}, "Enter the message to post"),
        ({"message": "   "}, "Enter the message to post"),
        ({"message": "Seats: [MISSING]"}, r"\[MISSING\]"),
        ({"message": "x" * 4001}, "too long"),
        ({"notes": "x" * 2001}, "Notes are too long"),
        ({"post_method": "none", "message": "", "notes": ""}, "why no close-out update"),
        ({"vector_case_closed": False}, "Close the case in Vector first"),
        ({"vector_case_closed": "yes"}, "Close the case in Vector first"),
    ],
)
def test_invalid_close_out_changes_nothing(over, message):
    s, cp_id = make_state()
    with pytest.raises(ValueError, match=message):
        decide(s, cp_id, done(**over))
    assert s.stage == RenewalStage.CLOSE and s.case.status != CaseStatus.CLOSED
    assert s.find_checkpoint(cp_id).is_open and s.audit_trail == []


def test_cannot_post_without_a_chat_space():
    s, cp_id = make_state(chat=None)
    with pytest.raises(ValueError, match="no Chat space"):
        decide(s, cp_id, done())
    decide(s, cp_id, done(post_method="manual"))      # posting it yourself is still fine
    assert s.stage == RenewalStage.DONE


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


class Recorder:
    def __init__(self, fail: Exception | None = None):
        self.calls, self.fail = [], fail

    async def __call__(self, *args):
        self.calls.append(args)
        if self.fail:
            raise self.fail


def post(store, cp_id, decision, post_update=None, run=None):
    app = FastAPI()
    app.include_router(build_router(store, run_case=run, post_update=post_update))
    return TestClient(app).post(
        f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": decision, "analyst_email": "a@x.com"}
    )


def test_the_update_is_posted_to_the_chat_space_then_the_case_is_closed():
    s, cp_id = make_state()
    store, chat, run = FakeStore(s), Recorder(), Recorder()

    res = post(store, cp_id, done(message="Edited update."), post_update=chat, run=run)

    assert res.status_code == 200
    assert chat.calls == [("spaces/AAA", "Edited update.")]
    saved = store.state
    assert saved.stage == RenewalStage.DONE and saved.case.status == CaseStatus.CLOSED
    assert saved.checkpoints[0].decision["posted"] is True
    assert [a.action for a in saved.audit_trail][-3:] == ["checkpoint_resolved", "close_out_posted", "case_closed"]
    assert run.calls == [("c1",)]


def test_shadow_mode_and_manual_updates_never_touch_chat():
    s, cp_id = make_state(shadow=True)
    chat = Recorder()
    assert post(FakeStore(s), cp_id, done(), post_update=chat).status_code == 200
    assert chat.calls == []

    s2, cp2 = make_state()
    assert post(FakeStore(s2), cp2, done(post_method="manual"), post_update=chat).status_code == 200
    assert chat.calls == []


def test_failed_chat_post_leaves_the_case_open_and_retryable():
    s, cp_id = make_state()
    store, run = FakeStore(s), Recorder()

    res = post(store, cp_id, done(), post_update=Recorder(fail=RuntimeError("403 chat.googleapis.com")), run=run)

    assert res.status_code == 502 and "Nothing was changed" in res.json()["detail"]
    assert "403" not in res.json()["detail"]            # internals stay in the server log
    assert store.saved == 0 and run.calls == []
    assert store.state.stage == RenewalStage.CLOSE and store.state.find_checkpoint(cp_id).is_open


def test_posting_without_a_configured_poster_is_refused():
    s, cp_id = make_state()
    store = FakeStore(s)
    assert post(store, cp_id, done(), post_update=None).status_code == 503
    assert store.saved == 0


def test_the_closed_audit_entry_is_only_written_for_the_close_out_checkpoint():
    s, _ = make_state()
    other = s.add_checkpoint(CheckpointType.TASK, "Something else")
    store = FakeStore(s)
    assert post(store, other.id, {}).status_code == 200
    assert "case_closed" not in [a.action for a in store.state.audit_trail]
