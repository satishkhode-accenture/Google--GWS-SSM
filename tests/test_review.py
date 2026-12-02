from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.models.case import Document, RenewalCase
from gws_ssm.models.renewal_state import RenewalState, RenewalStage
from gws_ssm.review import ReviewPayload, apply_review, build_router, needs_review, queue_item


def make_state(
    case_id="c1",
    pending=None,
    docs=None,
    updated_at=None,
    stage=RenewalStage.RESEARCH,
) -> RenewalState:
    s = RenewalState(
        case_id=case_id,
        stage=stage,
        case=RenewalCase(case_id=case_id, domain=f"{case_id}.com", customer_name=f"Customer {case_id}"),
        analyst_pending_items=pending or [],
    )
    s.case.documents = docs or []
    if updated_at:
        s.updated_at = updated_at
    return s


def doc(doc_id="order.pdf", fields=None, doubtful=None) -> Document:
    return Document(
        doc_id=doc_id,
        doc_type="order_form",
        extracted_fields=fields if fields is not None else {"end_date": "2027-01-31", "seats": 500},
        doubtful_fields=doubtful if doubtful is not None else ["end_date"],
    )


# ── needs_review / queue_item ────────────────────────────────────────────────

def test_needs_review_for_pending_items_or_doubtful_fields():
    assert not needs_review(make_state())
    assert needs_review(make_state(pending=["Do a thing"]))
    assert needs_review(make_state(docs=[doc()]))
    assert not needs_review(make_state(docs=[doc(doubtful=[])]))


def test_queue_item_shape_and_missing_field_flag():
    s = make_state(
        pending=["Review 2 doubtful field(s) in order.pdf"],
        docs=[doc(fields={"end_date": "2027-01-31"}, doubtful=["end_date", "signers"])],
    )
    item = queue_item(s)
    assert item["case_id"] == "c1"
    assert item["customer_name"] == "Customer c1"
    assert item["doubtful_count"] == 2
    assert item["pending_items"] == ["Review 2 doubtful field(s) in order.pdf"]
    d = item["documents"][0]
    assert d["doubtful"] == [
        {"field": "end_date", "value": "2027-01-31", "present": True},
        {"field": "signers", "value": None, "present": False},
    ]


# ── apply_review ─────────────────────────────────────────────────────────────

def test_correction_updates_value_and_clears_flag():
    s = make_state(docs=[doc()])
    apply_review(s, ReviewPayload(doc_id="order.pdf", corrections={"end_date": "2027-02-28"}, analyst_email="a@x.com"))
    d = s.case.documents[0]
    assert d.extracted_fields["end_date"] == "2027-02-28"
    assert d.doubtful_fields == []


def test_confirm_keeps_value_and_clears_flag():
    s = make_state(docs=[doc()])
    apply_review(s, ReviewPayload(doc_id="order.pdf", confirmed=["end_date"]))
    d = s.case.documents[0]
    assert d.extracted_fields["end_date"] == "2027-01-31"
    assert d.doubtful_fields == []


def test_partial_review_keeps_remaining_and_pending_item():
    s = make_state(
        pending=["Review 2 doubtful field(s) in order.pdf"],
        docs=[doc(fields={"a": 1, "b": 2}, doubtful=["a", "b"])],
    )
    result = apply_review(s, ReviewPayload(doc_id="order.pdf", confirmed=["a"]))
    assert result["remaining_doubtful"] == ["b"]
    assert s.analyst_pending_items == ["Review 2 doubtful field(s) in order.pdf"]


def test_finishing_a_document_drops_only_its_review_pending_items():
    s = make_state(
        pending=[
            "Review 1 doubtful field(s) in order.pdf",
            "Review document: order.pdf",
            "Review 1 doubtful field(s) in other.pdf",
            "Provide Skyvine-approved SKU pricing.",
        ],
        docs=[doc(), doc("other.pdf", doubtful=["x"], fields={"x": 1})],
    )
    apply_review(s, ReviewPayload(doc_id="order.pdf", confirmed=["end_date"]))
    assert s.analyst_pending_items == [
        "Review 1 doubtful field(s) in other.pdf",
        "Provide Skyvine-approved SKU pricing.",
    ]


def test_review_is_audited():
    s = make_state(docs=[doc()])
    apply_review(s, ReviewPayload(doc_id="order.pdf", corrections={"end_date": "x"}, analyst_email="a@x.com"))
    entry = s.audit_trail[-1]
    assert (entry.actor, entry.action, entry.source_ref) == ("analyst", "doubtful_fields_reviewed", "order.pdf")
    assert entry.details["by"] == "a@x.com"
    assert entry.details["corrected"] == ["end_date"]
    assert entry.details["remaining"] == 0


def test_structured_values_are_stored_as_given():
    s = make_state(docs=[doc(fields={"skus": [{"sku_id": "A", "quantity": 1}]}, doubtful=["skus"])])
    apply_review(s, ReviewPayload(doc_id="order.pdf", corrections={"skus": [{"sku_id": "A", "quantity": 5}]}))
    assert s.case.documents[0].extracted_fields["skus"] == [{"sku_id": "A", "quantity": 5}]


def test_review_errors():
    s = make_state(docs=[doc()])
    with pytest.raises(KeyError):
        apply_review(s, ReviewPayload(doc_id="nope.pdf", confirmed=["end_date"]))
    with pytest.raises(ValueError, match="Not flagged as doubtful"):
        apply_review(s, ReviewPayload(doc_id="order.pdf", corrections={"seats": 1}))
    with pytest.raises(ValueError, match="Nothing to review"):
        apply_review(s, ReviewPayload(doc_id="order.pdf"))
    # Failed attempts must not have changed anything.
    assert s.case.documents[0].doubtful_fields == ["end_date"]
    assert s.audit_trail == []


# ── HTTP routes ──────────────────────────────────────────────────────────────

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


def client_for(store: FakeStore) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(store))
    return TestClient(app)


def test_queue_lists_only_cases_needing_review_oldest_first():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    store = FakeStore(
        make_state("new", docs=[doc()], updated_at=now),
        make_state("old", pending=["Do a thing"], updated_at=now - timedelta(hours=5)),
        make_state("clean"),
    )
    body = client_for(store).get("/review/queue").json()
    assert body["count"] == 2
    assert [i["case_id"] for i in body["items"]] == ["old", "new"]


def test_empty_queue():
    assert client_for(FakeStore()).get("/review/queue").json() == {"count": 0, "items": []}


def test_review_endpoint_saves_and_returns_remaining_state():
    store = FakeStore(make_state(pending=["Review 1 doubtful field(s) in order.pdf"], docs=[doc()]))
    res = client_for(store).post(
        "/cases/c1/documents/review",
        json={"doc_id": "order.pdf", "corrections": {"end_date": "2027-03-31"}, "analyst_email": "a@x.com"},
    )
    assert res.status_code == 200
    assert res.json()["remaining_doubtful"] == []
    assert res.json()["pending_items"] == []
    assert store.saved == ["c1"]
    assert store.states["c1"].case.documents[0].extracted_fields["end_date"] == "2027-03-31"


def test_review_endpoint_error_codes_and_no_save_on_failure():
    store = FakeStore(make_state(docs=[doc()]))
    c = client_for(store)
    assert c.post("/cases/missing/documents/review", json={"doc_id": "x", "confirmed": ["a"]}).status_code == 404
    assert c.post("/cases/c1/documents/review", json={"doc_id": "nope.pdf", "confirmed": ["end_date"]}).status_code == 404
    assert c.post("/cases/c1/documents/review", json={"doc_id": "order.pdf", "corrections": {"seats": 1}}).status_code == 422
    assert c.post("/cases/c1/documents/review", json={"doc_id": "order.pdf"}).status_code == 422
    assert store.saved == []


def test_review_page_is_served():
    res = client_for(FakeStore()).get("/review")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert "Analyst review queue" in res.text


def test_page_renders_data_without_innerhtml():
    # Extracted text comes from OCR and is untrusted; the page must never inject it as HTML.
    html = client_for(FakeStore()).get("/review").text
    assert "innerHTML" not in html
    assert "document.write" not in html
