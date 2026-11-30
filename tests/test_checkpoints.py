from __future__ import annotations

from gws_ssm.models.case import RenewalCase
from gws_ssm.models.checkpoint import CheckpointStatus, CheckpointType
from gws_ssm.models.renewal_state import RenewalState


def new_state(**kw) -> RenewalState:
    return RenewalState(
        case_id="c1",
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
        **kw,
    )


def test_pending_items_are_derived_from_open_checkpoints():
    s = new_state()
    s.add_checkpoint(CheckpointType.TASK, "first")
    cp = s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "second")
    assert s.analyst_pending_items == ["first", "second"]

    s.resolve_checkpoint(cp, by="a@x.com", decision={"ok": True})
    assert s.analyst_pending_items == ["first"]
    assert cp.status == CheckpointStatus.RESOLVED
    assert cp.resolved_by == "a@x.com"
    assert cp.resolved_at is not None
    assert cp.decision == {"ok": True}


def test_add_checkpoint_is_idempotent_per_type_and_key():
    s = new_state()
    a = s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review quote")
    b = s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review quote")  # orchestrator re-run
    assert a is b
    assert len(s.checkpoints) == 1

    # Different key (e.g. another document) is a separate checkpoint.
    s.add_checkpoint(CheckpointType.FIELD_REVIEW, "doc 1", key="a.pdf")
    s.add_checkpoint(CheckpointType.FIELD_REVIEW, "doc 2", key="b.pdf")
    s.add_checkpoint(CheckpointType.FIELD_REVIEW, "doc 1 again", key="a.pdf")
    assert len(s.open_checkpoints(CheckpointType.FIELD_REVIEW)) == 2


def test_resolved_checkpoint_can_be_reopened_by_adding_again():
    s = new_state()
    cp = s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide pricing")
    s.resolve_checkpoint(cp)
    again = s.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide pricing")
    assert again is not cp
    assert len(s.open_checkpoints()) == 1


def test_has_resolved_and_open_filters():
    s = new_state()
    assert not s.has_resolved(CheckpointType.PRICING_CONFIRM)
    cp = s.add_checkpoint(CheckpointType.PRICING_CONFIRM, "Confirm pricing")
    assert not s.has_resolved(CheckpointType.PRICING_CONFIRM)
    s.resolve_checkpoint(cp)
    assert s.has_resolved(CheckpointType.PRICING_CONFIRM)
    assert not s.has_resolved(CheckpointType.PRICING_CONFIRM, key="other")
    assert s.open_checkpoints() == []


def test_resolve_all_returns_count():
    s = new_state()
    s.add_checkpoint(CheckpointType.TASK, "a")
    s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "b")
    assert s.resolve_all_checkpoints(by="a@x.com") == 2
    assert s.analyst_pending_items == []
    assert s.resolve_all_checkpoints() == 0


def test_legacy_string_list_becomes_task_checkpoints():
    s = new_state(analyst_pending_items=["Do A", "Do B"])
    assert [c.type for c in s.checkpoints] == [CheckpointType.TASK, CheckpointType.TASK]
    assert s.analyst_pending_items == ["Do A", "Do B"]


def test_old_firestore_document_loads():
    # What a pre-checkpoint document looks like in Firestore.
    old = new_state().model_dump(mode="json")
    old.pop("checkpoints")
    old["analyst_pending_items"] = ["Review and submit the quote in Vector."]
    s = RenewalState.model_validate(old)
    assert s.open_checkpoints()[0].title == "Review and submit the quote in Vector."


def test_dump_includes_pending_items_for_the_workflow_and_round_trips():
    s = new_state()
    s.add_checkpoint(CheckpointType.ENTITY_CHOICE, "Which entity?", payload={"candidates": [{"a": 1}]})
    cp2 = s.add_checkpoint(CheckpointType.TASK, "other")
    s.resolve_checkpoint(cp2)

    dumped = s.model_dump(mode="json")
    assert dumped["analyst_pending_items"] == ["Which entity?"]  # Cloud Workflow reads this key

    back = RenewalState.model_validate(dumped)
    assert back.analyst_pending_items == ["Which entity?"]
    assert len(back.checkpoints) == 2  # resolved history is kept, not re-derived from the strings
    assert back.checkpoints[0].payload == {"candidates": [{"a": 1}]}


def test_all_resolved_state_does_not_resurrect_tasks_on_reload():
    s = new_state(analyst_pending_items=["old task"])
    s.resolve_all_checkpoints()
    back = RenewalState.model_validate(s.model_dump(mode="json"))
    assert back.analyst_pending_items == []
