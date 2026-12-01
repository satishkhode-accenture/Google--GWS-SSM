"""Entity-choice checkpoint: decision validation and the resolve endpoint."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import Document, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import RenewalState
from gws_ssm.review import (
    CheckpointNotOpen,
    ReviewPayload,
    apply_checkpoint_decision,
    apply_review,
    build_router,
    needs_review,
    queue_item,
)

CANDIDATES = [
    {"legal_entity_id": "LE1", "legal_entity_name": "Acme Inc", "contact_id": "C1",
     "contact_name": "Ann", "billing_account_id": "B1", "ppid": "P1", "close_date": "2025-01-01"},
    {"legal_entity_id": "LE2", "legal_entity_name": "Acme GmbH", "contact_id": "C2",
     "contact_name": "Bob", "billing_account_id": "B2", "ppid": "P2"},
    {"legal_entity_name": "No ids", "contact_name": "Cy"},
]


def make_state(docs=None) -> RenewalState:
    s = RenewalState(
        case_id="c1",
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
    )
    s.case.documents = docs or []
    return s


def entity_state() -> tuple[RenewalState, str]:
    s = make_state()
    cp = s.add_checkpoint(
        CheckpointType.ENTITY_CHOICE,
        "Which entity?",
        payload={"question": "Which entity?", "candidates": CANDIDATES},
    )
    return s, cp.id


def order_doc(doubtful=("end_date",), fields=None) -> Document:
    return Document(
        doc_id="order.pdf",
        doc_type="order_form",
        extracted_fields=fields if fields is not None else {"end_date": "2027-01-31", "a": 1, "b": 2},
        doubtful_fields=list(doubtful),
    )


# ── queue payload ────────────────────────────────────────────────────────────

def test_queue_item_exposes_open_checkpoints_with_payload():
    s, cp_id = entity_state()
    item = queue_item(s)
    (cp,) = item["checkpoints"]
    assert cp["id"] == cp_id and cp["type"] == "entity_choice"
    assert cp["payload"]["candidates"] == CANDIDATES
    assert item["pending_items"] == ["Which entity?"]


def test_resolved_checkpoints_leave_the_queue():
    s, cp_id = entity_state()
    apply_checkpoint_decision(s, cp_id, {"candidate_index": 0}, "a@x.com")
    assert queue_item(s)["checkpoints"] == []
    assert not needs_review(s)


# ── decisions ────────────────────────────────────────────────────────────────

def test_choosing_a_candidate_stores_the_entity_where_the_orchestrator_reads_it():
    s, cp_id = entity_state()
    cp = apply_checkpoint_decision(s, cp_id, {"candidate_index": 1}, "a@x.com")

    assert s.case.metadata["entity_resolution"] == {
        "legal_entity_id": "LE2", "legal_entity_name": "Acme GmbH", "contact_id": "C2",
        "contact_name": "Bob", "billing_account_id": "B2", "ppid": "P2",
        "auto_resolved": True, "source": "analyst",
    }
    assert cp.decision["mode"] == "candidate" and cp.decision["candidate_index"] == 1
    assert cp.resolved_by == "a@x.com"
    entry = s.audit_trail[-1]
    assert (entry.action, entry.source_ref) == ("checkpoint_resolved", cp_id)


def test_manual_entity_keeps_only_known_fields_and_trims():
    s, cp_id = entity_state()
    apply_checkpoint_decision(
        s,
        cp_id,
        {"manual": {"legal_entity_id": " LE9 ", "contact_id": "C9", "ppid": 123,
                    "evil": "x", "contact_name": "   "}},
    )
    stored = s.case.metadata["entity_resolution"]
    assert stored["legal_entity_id"] == "LE9"
    assert stored["ppid"] == "123"
    assert "evil" not in stored and "contact_name" not in stored


@pytest.mark.parametrize(
    "decision, message",
    [
        ({}, "candidate_index or manual"),
        ({"candidate_index": 3}, "candidate_index must be"),
        ({"candidate_index": -1}, "candidate_index must be"),
        ({"candidate_index": "0"}, "candidate_index must be"),
        ({"candidate_index": True}, "candidate_index must be"),
        ({"candidate_index": 2}, "legal_entity_id, contact_id"),  # candidate lacks the IDs
        ({"manual": {"legal_entity_id": "LE1"}}, "contact_id"),
        ({"manual": "LE1"}, "candidate_index or manual"),
    ],
)
def test_invalid_entity_decisions_change_nothing(decision, message):
    s, cp_id = entity_state()
    with pytest.raises(ValueError, match=message):
        apply_checkpoint_decision(s, cp_id, decision)
    assert "entity_resolution" not in s.case.metadata
    assert s.find_checkpoint(cp_id).is_open
    assert s.audit_trail == []


def test_resolving_twice_or_unknown_checkpoint_fails():
    s, cp_id = entity_state()
    apply_checkpoint_decision(s, cp_id, {"candidate_index": 0})
    with pytest.raises(CheckpointNotOpen):
        apply_checkpoint_decision(s, cp_id, {"candidate_index": 1})
    with pytest.raises(KeyError):
        apply_checkpoint_decision(s, "nope", {})


def test_generic_checkpoint_is_just_acknowledged():
    s = make_state()
    cp = s.add_checkpoint(CheckpointType.TASK, "Do something without its own screen")
    apply_checkpoint_decision(s, cp.id, {"note": "looks fine"}, "a@x.com")
    assert cp.decision == {"note": "looks fine"} and not cp.is_open
    assert "entity_resolution" not in s.case.metadata


def test_field_review_checkpoint_cannot_be_dismissed_while_fields_are_doubtful():
    s = make_state(docs=[order_doc()])
    cp = s.add_checkpoint(CheckpointType.FIELD_REVIEW, "Review order.pdf", key="order.pdf")
    with pytest.raises(ValueError, match="doubtful fields"):
        apply_checkpoint_decision(s, cp.id, {})
    apply_review(s, ReviewPayload(doc_id="order.pdf", confirmed=["end_date"]))
    assert not cp.is_open  # resolved by finishing the review


def test_field_review_checkpoint_without_doubtful_fields_can_be_marked_done():
    s = make_state(docs=[Document(doc_id="scan.pdf", doc_type="supporting")])
    cp = s.add_checkpoint(CheckpointType.FIELD_REVIEW, "Review document: scan.pdf", key="scan.pdf")
    apply_checkpoint_decision(s, cp.id, {})
    assert not cp.is_open


# ── HTTP ─────────────────────────────────────────────────────────────────────

class FakeStore:
    def __init__(self, *states: RenewalState) -> None:
        self.states = {s.case_id: s for s in states}
        self.saved: list[str] = []

    async def load(self, case_id):
        s = self.states.get(case_id)
        return s.model_copy(deep=True) if s else None

    async def record_effect(self, state, key, value):
        state.effects[key] = value

    async def save(self, state):
        self.states[state.case_id] = state
        self.saved.append(state.case_id)

    async def list_with_pending(self):
        return list(self.states.values())


class RunRecorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, case_id: str) -> None:
        self.calls.append(case_id)


def client(store: FakeStore, run=None) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(store, run_case=run))
    return TestClient(app)


def test_resolve_endpoint_saves_decision_and_reruns_the_case():
    s, cp_id = entity_state()
    store, run = FakeStore(s), RunRecorder()

    res = client(store, run).post(
        f"/cases/c1/checkpoints/{cp_id}/resolve",
        json={"decision": {"candidate_index": 0}, "analyst_email": "a@x.com"},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "resolved" and res.json()["pending_items"] == []
    assert store.states["c1"].case.metadata["entity_resolution"]["legal_entity_id"] == "LE1"
    assert run.calls == ["c1"]


def test_resolve_endpoint_errors_do_not_save_or_run():
    s, cp_id = entity_state()
    store, run = FakeStore(s), RunRecorder()
    c = client(store, run)

    assert c.post("/cases/zzz/checkpoints/x/resolve", json={}).status_code == 404
    assert c.post("/cases/c1/checkpoints/nope/resolve", json={}).status_code == 404
    assert c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": {}}).status_code == 422
    assert store.saved == [] and run.calls == []

    ok = {"decision": {"candidate_index": 0}}
    assert c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json=ok).status_code == 200
    assert c.post(f"/cases/c1/checkpoints/{cp_id}/resolve", json=ok).status_code == 409
    assert run.calls == ["c1"]  # only the successful call triggered a run


def test_review_document_reruns_case_only_when_no_doubtful_fields_remain():
    s = make_state(docs=[order_doc(doubtful=("a", "b"))])
    run = RunRecorder()
    c = client(FakeStore(s), run)

    c.post("/cases/c1/documents/review", json={"doc_id": "order.pdf", "confirmed": ["a"]})
    assert run.calls == []
    c.post("/cases/c1/documents/review", json={"doc_id": "order.pdf", "confirmed": ["b"]})
    assert run.calls == ["c1"]


def test_endpoints_work_without_a_run_hook():
    s, cp_id = entity_state()
    res = client(FakeStore(s)).post(
        f"/cases/c1/checkpoints/{cp_id}/resolve", json={"decision": {"candidate_index": 0}}
    )
    assert res.status_code == 200
