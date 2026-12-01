"""Quotes and agreements that a send-back or re-draft replaces are tracked, not left behind in Vector.

Regression: sending a quote back for new pricing, or re-drafting an agreement, simply dropped the
old ID from the case. Vector has no cancel call here, so the replaced quote/agreement stayed as an
unmentioned draft, and the stale quote ID was still on the case.
"""

from __future__ import annotations

import pytest

from gws_ssm.models.case import RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import RenewalQuote
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import apply_checkpoint_decision, open_orphans


def decide(s, cp, decision):
    return apply_checkpoint_decision(s, cp.id, decision, "a@x.com")


def quote_state(*, shadow=False):
    s = RenewalState(
        case_id="c1", stage=RenewalStage.QUOTE, shadow_mode=shadow,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme", opportunity_id="OPP-1",
                         quote_id=None if shadow else "Q-1"),
        quote=RenewalQuote(quote_id=None if shadow else "Q-1", opportunity_id="OPP-1", domain="acme.com"),
    )
    s.case.metadata["approved_skus"] = [{"sku_id": "GWS-BS"}]
    return s, s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review")


def agreement_state(*, shadow=False):
    s = RenewalState(
        case_id="c1", stage=RenewalStage.CLOSE, shadow_mode=shadow,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme", opportunity_id="OPP-1",
                         quote_id="Q-1"),
        quote=RenewalQuote(quote_id="Q-1", opportunity_id="OPP-1", domain="acme.com"),
        agreement_draft_id="SHADOW-AGR-ID" if shadow else "AGR-1",
    )
    return s, s.add_checkpoint(CheckpointType.AGREEMENT_REVIEW, "Review", key="drafted")


# ── quote send-back ──────────────────────────────────────────────────────────

def test_sending_a_quote_back_asks_the_analyst_to_withdraw_the_old_one_and_forgets_its_id():
    s, cp = quote_state()
    decide(s, cp, {"action": "send_back", "note": "Wrong discount"})

    (task,) = open_orphans(s)
    assert task.type == CheckpointType.TASK and "quote Q-1" in task.title
    assert task.payload["vector_id"] == "Q-1" and task.payload["opportunity_id"] == "OPP-1"
    assert s.case.quote_id is None and s.quote is None        # nothing may keep using the replaced quote


def test_a_second_send_back_flags_the_second_quote_too():
    s, cp = quote_state()
    decide(s, cp, {"action": "send_back", "note": "x"})
    s.quote = RenewalQuote(quote_id="Q-2", opportunity_id="OPP-1", domain="acme.com")
    s.case.quote_id = "Q-2"
    cp2 = s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review")
    decide(s, cp2, {"action": "send_back", "note": "y"})

    assert sorted(c.payload["vector_id"] for c in open_orphans(s)) == ["Q-1", "Q-2"]


def test_shadow_mode_created_nothing_so_nothing_is_flagged():
    s, cp = quote_state(shadow=True)
    decide(s, cp, {"action": "send_back", "note": "x"})
    assert open_orphans(s) == []


def test_a_failed_send_back_flags_nothing():
    s, cp = quote_state()
    with pytest.raises(ValueError):
        decide(s, cp, {"action": "send_back", "note": ""})
    assert open_orphans(s) == [] and s.case.quote_id == "Q-1" and s.quote is not None


# ── agreement re-draft ───────────────────────────────────────────────────────

def test_redrafting_an_agreement_asks_the_analyst_to_withdraw_the_old_draft():
    s, cp = agreement_state()
    decide(s, cp, {"action": "redraft", "note": "Wrong signer"})

    (task,) = open_orphans(s)
    assert "agreement AGR-1" in task.title and task.payload["vector_id"] == "AGR-1"
    assert s.agreement_draft_id is None


def test_a_shadow_agreement_is_not_flagged():
    s, cp = agreement_state(shadow=True)
    decide(s, cp, {"action": "redraft", "note": "Wrong signer"})
    assert open_orphans(s) == []


# ── the task and closing out ─────────────────────────────────────────────────

def test_the_task_is_an_ordinary_mark_done_task_and_is_not_duplicated():
    s, cp = quote_state()
    decide(s, cp, {"action": "send_back", "note": "x"})
    (task,) = open_orphans(s)

    from gws_ssm.review import flag_orphan
    flag_orphan(s, "quote", "Q-1", "again")               # same object flagged twice
    assert len(open_orphans(s)) == 1

    decide(s, task, {})
    assert open_orphans(s) == []


def close_state_with_orphan():
    s, cp = agreement_state()
    s.provisioning_ok, s.booking_order_id = True, "ORD-1"
    from gws_ssm.review import flag_orphan
    flag_orphan(s, "agreement", "AGR-0", "re-drafted")
    close = s.add_checkpoint(CheckpointType.CLOSE_OUT, "Close", payload={"draft_message": "done"})
    return s, close


def test_the_case_cannot_be_closed_while_a_replaced_draft_is_still_in_vector():
    s, close = close_state_with_orphan()
    with pytest.raises(ValueError, match="Withdraw the superseded quote/agreement.*agreement AGR-0"):
        decide(s, close, {"post_method": "manual", "vector_case_closed": True})
    assert s.stage != RenewalStage.DONE and close.is_open


def test_it_can_be_closed_once_the_task_is_done():
    s, close = close_state_with_orphan()
    decide(s, open_orphans(s)[0], {})
    decide(s, close, {"post_method": "manual", "vector_case_closed": True})
    assert s.stage == RenewalStage.DONE
