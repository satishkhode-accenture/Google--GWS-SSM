"""POST /cases/{id}/document and the audit logger's threading."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import gws_ssm
from gws_ssm.llm import LlmOutputError
from gws_ssm.models.case import Document, RenewalCase
from gws_ssm.models.renewal_state import RenewalState

SRC = Path(gws_ssm.__file__).parent
ROOT = SRC.parent.parent


@pytest.fixture
def app(monkeypatch):
    """The real main.py, with everything that needs cloud SDKs stubbed."""
    for name in ("infra", "connectors", "orchestrator", "services"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in (
        "gws_ssm.infra.firestore", "gws_ssm.connectors.vector", "gws_ssm.connectors.workspace",
        "gws_ssm.orchestrator.renewal_orchestrator", "gws_ssm.services.opportunity_scanner",
    ):
        monkeypatch.setitem(sys.modules, name, MagicMock())

    spec = importlib.util.spec_from_file_location("main_under_test", ROOT / "main.py")
    main = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "main_under_test", main)   # pydantic resolves annotations through it
    spec.loader.exec_module(main)  # type: ignore[union-attr]

    class Store:
        def __init__(self) -> None:
            self.state = RenewalState(
                case_id="c1", case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"))
            self.saved = 0

        async def load(self, case_id):
            return self.state.model_copy(deep=True) if case_id == "c1" else None

        async def save(self, state):
            self.state, self.saved = state, self.saved + 1

    class Vector:
        async def get_case(self, case_id):
            return {"id": case_id}

    class Intake:
        def __init__(self) -> None:
            self.calls, self.result, self.error = [], None, None

        async def process(self, **kw):
            self.calls.append(kw)
            if self.error:
                raise self.error
            return self.result

    store, intake = Store(), Intake()
    monkeypatch.setattr(main, "_store", store)
    monkeypatch.setattr(main, "_vector", Vector())
    monkeypatch.setattr(main, "_get_intake", lambda: intake)
    return types.SimpleNamespace(client=TestClient(main.app), store=store, intake=intake, main=main)


def upload(app, content: bytes = b"%PDF-1.4", filename="order.pdf", case="c1"):
    return app.client.post(f"/cases/{case}/document", json={
        "filename": filename, "mime_type": "application/pdf",
        "content_base64": base64.b64encode(content).decode(),
    })


def doc(name="order.pdf", doubtful=(), fields=None) -> Document:
    return Document(doc_id=name, doc_type="order_form", extracted_fields=fields or {"seats": 5},
                    doubtful_fields=list(doubtful))


def test_a_good_upload_is_processed_saved_and_flags_doubtful_fields(app):
    app.intake.result = doc(doubtful=["end_date"], fields={"seats": 5, "end_date": "2027-01-31"})
    res = upload(app)

    assert res.status_code == 200
    assert res.json() == {"doc_type": "order_form", "doubtful_fields": ["end_date"],
                          "extracted_fields": {"seats": 5, "end_date": "2027-01-31"}}
    (call,) = app.intake.calls
    assert call["file_bytes"] == b"%PDF-1.4" and call["filename"] == "order.pdf"
    assert call["vector_case"] == {"id": "c1"}
    (cp,) = app.store.state.open_checkpoints()
    assert cp.type == "field_review" and cp.key == "order.pdf"


def test_a_clean_document_opens_no_review_task(app):
    app.intake.result = doc()
    assert upload(app).status_code == 200
    assert app.store.state.open_checkpoints() == []


@pytest.mark.parametrize("content", ["not base64!!", "abc", "%%%%"])
def test_invalid_base64_is_rejected_before_any_work(app, content):
    res = app.client.post("/cases/c1/document", json={
        "filename": "x.pdf", "mime_type": "application/pdf", "content_base64": content})
    assert res.status_code == 422 and "base64" in res.json()["detail"]
    assert app.intake.calls == [] and app.store.saved == 0


def test_an_empty_file_is_rejected(app):
    res = upload(app, content=b"")
    assert res.status_code == 422 and "empty" in res.json()["detail"]
    assert app.intake.calls == []


def test_an_unknown_case_is_404(app):
    assert upload(app, case="nope").status_code == 404
    assert app.intake.calls == []


def test_an_unreadable_model_answer_is_a_502_that_saves_nothing(app):
    app.intake.error = LlmOutputError("The document intake agent did not return valid JSON")
    res = upload(app)

    assert res.status_code == 502
    assert "try uploading it again" in res.json()["detail"]
    assert "valid JSON" not in res.json()["detail"]      # internals stay in the server log
    assert app.store.saved == 0 and app.store.state.case.documents == []


def test_uploading_the_same_file_again_replaces_it(app):
    app.intake.result = doc(fields={"seats": 5}, doubtful=["seats"])
    upload(app)
    app.intake.result = doc(fields={"seats": 6})
    upload(app)

    (only,) = app.store.state.case.documents
    assert only.extracted_fields == {"seats": 6} and only.doubtful_fields == []


def test_other_documents_are_left_alone_when_one_is_replaced(app):
    app.intake.result = doc("pricing.pdf")
    upload(app, filename="pricing.pdf")
    app.intake.result = doc("order.pdf")
    upload(app)
    upload(app)

    assert sorted(d.doc_id for d in app.store.state.case.documents) == ["order.pdf", "pricing.pdf"]


def test_the_intake_agent_is_built_once_not_per_request(monkeypatch):
    # Building it loads the embedding model and opens BigQuery and HTTP clients.
    for name in ("infra", "connectors", "orchestrator", "services", "agents"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in (
        "gws_ssm.infra.firestore", "gws_ssm.connectors.vector", "gws_ssm.connectors.workspace",
        "gws_ssm.orchestrator.renewal_orchestrator", "gws_ssm.services.opportunity_scanner",
    ):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    built = []
    fake_module = types.ModuleType("gws_ssm.agents.document_intake")
    fake_module.DocumentIntakeAgent = lambda: built.append(1) or object()
    monkeypatch.setitem(sys.modules, "gws_ssm.agents.document_intake", fake_module)

    spec = importlib.util.spec_from_file_location("main_under_test2", ROOT / "main.py")
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)  # type: ignore[union-attr]

    first, second = main._get_intake(), main._get_intake()
    assert first is second and built == [1]


# ── audit logger ─────────────────────────────────────────────────────────────

@pytest.fixture
def AuditLogger(monkeypatch):
    pkg = types.ModuleType("gws_ssm.infra")
    pkg.__path__ = [str(SRC / "infra")]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gws_ssm.infra", pkg)
    monkeypatch.delitem(sys.modules, "gws_ssm.infra.bigquery", raising=False)
    return importlib.import_module("gws_ssm.infra.bigquery").AuditLogger


async def test_audit_writes_run_off_the_event_loop(AuditLogger):
    seen: dict[str, int] = {}

    class Client:
        def insert_rows_json(self, table, rows):
            seen["thread"] = threading.get_ident()
            seen["rows"] = rows
            return []

    logger = AuditLogger.__new__(AuditLogger)
    logger._client, logger._table = Client(), "p.d.t"
    await logger.log(case_id="c1", actor="a", action="x", details={"k": 1})

    assert seen["thread"] != threading.get_ident()      # the blocking BigQuery call left the loop's thread
    assert seen["rows"][0]["case_id"] == "c1" and seen["rows"][0]["action"] == "x"


async def test_a_slow_audit_write_does_not_stall_other_work(AuditLogger):
    class SlowClient:
        def insert_rows_json(self, table, rows):
            import time
            time.sleep(0.3)
            return []

    logger = AuditLogger.__new__(AuditLogger)
    logger._client, logger._table = SlowClient(), "p.d.t"

    import time

    stamps: list[float] = [time.monotonic()]       # the ticker's start counts as its first tick

    async def ticker():
        for _ in range(15):
            await asyncio.sleep(0.02)
            stamps.append(time.monotonic())

    # The ticker goes first so it is already waiting when the write starts.
    await asyncio.gather(ticker(), logger.log(case_id="c1", actor="a", action="x"))

    # If the 0.3s write blocked the loop, one gap between ticks would be about 0.3s instead of 0.02s.
    longest_gap = max(b - a for a, b in zip(stamps, stamps[1:]))
    assert longest_gap < 0.15, f"event loop was stalled for {longest_gap:.2f}s"


# ── a save refused because the case changed meanwhile ────────────────────────

def _rival_saves_first(app, times):
    """The first ``times`` saves are refused, as if someone else saved the case just before."""
    from gws_ssm.models.renewal_state import CaseConflictError

    real_save, left = app.store.save, [times]

    async def save(state):
        if left[0] > 0:
            left[0] -= 1
            app.store.state.add_audit("rival", "saved_first")      # what the other writer stored
            raise CaseConflictError("changed")
        await real_save(state)

    app.store.save = save


def test_an_upload_that_loses_a_race_is_applied_to_the_fresh_case_not_dropped_or_overwriting(app):
    app.intake.result = doc(doubtful=["end_date"])
    _rival_saves_first(app, 1)

    res = upload(app)

    assert res.status_code == 200
    assert len(app.intake.calls) == 1                           # the slow reading is not redone
    assert [d.doc_id for d in app.store.state.case.documents] == ["order.pdf"]
    assert [a.action for a in app.store.state.audit_trail] == ["saved_first"]    # the rival's change survived
    assert len(app.store.state.open_checkpoints()) == 1


def test_an_upload_that_keeps_losing_the_race_answers_409(app):
    app.intake.result = doc()
    _rival_saves_first(app, 99)

    res = upload(app)

    assert res.status_code == 409 and "changed while you were working" in res.json()["detail"]


def test_advance_retries_on_a_fresh_copy(app):
    app.state_cp = app.store.state.add_checkpoint("task", "Do it")
    _rival_saves_first(app, 1)

    res = app.client.post("/cases/c1/advance", json={"analyst_email": "a@x.com"})

    assert res.status_code == 200
    assert app.store.state.open_checkpoints() == []
    assert [a.action for a in app.store.state.audit_trail] == ["saved_first", "checkpoint_resolved"]


def test_a_stray_conflict_is_a_409_not_a_500(app):
    app.intake.result = doc()
    _rival_saves_first(app, 99)
    res = app.client.post("/cases/c1/advance", json={})
    assert res.status_code == 409


# ── sign-in on the machine endpoints ─────────────────────────────────────────

def test_every_case_endpoint_needs_a_sign_in_when_auth_is_on(app):
    from fastapi import HTTPException

    async def refuse():
        raise HTTPException(status_code=401, detail="Sign in required")

    app.main.app.dependency_overrides[app.main._authenticate_any] = refuse
    try:
        calls = [
            app.client.post("/cases/scan"),
            app.client.post("/cases/c1/run"),
            app.client.post("/cases/c1/advance", json={}),
            app.client.get("/cases/c1"),
            upload(app),
        ]
    finally:
        app.main.app.dependency_overrides.clear()

    assert [r.status_code for r in calls] == [401] * 5
    assert app.store.saved == 0 and app.intake.calls == []
    assert app.client.get("/health").status_code == 200        # the liveness probe stays open
