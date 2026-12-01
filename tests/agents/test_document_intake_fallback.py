"""DocumentIntakeAgent must keep working when the RAG layer is unavailable.

``process()`` indexes the OCR text and prompts Gemini with retrieved passages. If indexing or
retrieval raises, or retrieval returns nothing, it must fall back to the first 4000 characters
of the OCR text instead of failing the case.

The agent module pulls in google-adk, Document AI and the connector/infra packages, none of which
are needed here, so the fixture stubs them out and loads the real module on top.
"""

from __future__ import annotations

import importlib
import json
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import gws_ssm

SRC_PKG = Path(gws_ssm.__file__).parent

FULL_TEXT = "HEAD-" + "a" * 3990 + "TAIL-BEYOND-4000-CHARS"  # 'TAIL' starts past char 4000
OCR = {"full_text": FULL_TEXT, "pages": []}
RETRIEVED = "--- order.pdf p.1 ---\nAcme Corp, 500 seats"


class FakeRag:
    def __init__(self, *, ingest_exc=None, context=RETRIEVED, retrieve_exc=None) -> None:
        self.ingest_exc, self.context, self.retrieve_exc = ingest_exc, context, retrieve_exc
        self.ingested: list[tuple] = []
        self.retrieved: list[str] = []

    async def ingest(self, case_id, doc_id, ocr_result):
        self.ingested.append((case_id, doc_id, ocr_result))
        if self.ingest_exc:
            raise self.ingest_exc
        return 1

    async def retrieve_context(self, case_id, *a, **k):
        self.retrieved.append(case_id)
        if self.retrieve_exc:
            raise self.retrieve_exc
        return self.context


class FakeAudit:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def log(self, **kw) -> None:
        self.events.append(kw)


def _stub_package(name: str, path: Path) -> types.ModuleType:
    """An empty package that still resolves real submodules (skips the heavy __init__)."""
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(path)]  # type: ignore[attr-defined]
    return pkg


@pytest.fixture
def intake(monkeypatch):
    prompts: list[str] = []
    final = {
        "doc_type": "order_form",
        "extracted_fields": {"customer_name": "Acme"},
        "doubtful_fields": ["end_date"],
    }

    stubs: dict[str, types.ModuleType] = {}
    for name in (
        "google.adk", "google.adk.agents", "google.cloud.documentai", "google.cloud.secretmanager",
    ):
        stubs[name] = types.ModuleType(name)
    stubs["google.adk.agents"].LlmAgent = lambda **kw: SimpleNamespace(**kw)
    stubs["google.cloud.documentai"].DocumentProcessorServiceClient = object
    stubs["gws_ssm.agents"] = _stub_package("gws_ssm.agents", SRC_PKG / "agents")
    stubs["gws_ssm.connectors"] = _stub_package("gws_ssm.connectors", SRC_PKG / "connectors")
    stubs["gws_ssm.infra"] = _stub_package("gws_ssm.infra", SRC_PKG / "infra")
    for name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, name, mod)

    # Drop anything imported against a previous stub set so each test loads cleanly.
    for name in list(sys.modules):
        if name.startswith(
            ("gws_ssm.agents.", "gws_ssm.connectors.", "gws_ssm.infra.", "gws_ssm.rag")
        ):
            monkeypatch.delitem(sys.modules, name)

    module = importlib.import_module("gws_ssm.agents.document_intake")
    monkeypatch.setattr(module, "_ocr_document", lambda file_bytes, mime_type: OCR)

    reply = {"text": json.dumps(final)}

    async def run_agent(agent, prompt):          # what the model "says"; see test_llm.py for the real thing
        prompts.append(prompt)
        return reply["text"]

    monkeypatch.setattr(module, "run_agent", run_agent)

    def make(rag: FakeRag) -> tuple[object, FakeAudit]:
        agent = module.DocumentIntakeAgent.__new__(module.DocumentIntakeAgent)
        agent._vector = object()
        agent._workspace = object()
        agent._audit = FakeAudit()
        agent._rag = rag
        agent._agent = object()
        return agent, agent._audit

    return SimpleNamespace(make=make, prompts=prompts, reply=reply)


async def _run(agent):
    return await agent.process(
        case_id="case-1",
        file_bytes=b"%PDF",
        mime_type="application/pdf",
        filename="order.pdf",
        vector_case={"id": "case-1"},
    )


async def test_uses_retrieved_passages_when_rag_works(intake):
    rag = FakeRag()
    agent, _ = intake.make(rag)
    await _run(agent)

    assert rag.ingested == [("case-1", "order.pdf", OCR)]
    assert rag.retrieved == ["case-1"]
    (prompt,) = intake.prompts
    assert RETRIEVED in prompt
    assert "HEAD-" not in prompt  # raw OCR text is not sent when retrieval succeeds


async def test_falls_back_to_truncated_ocr_when_ingest_fails(intake, caplog):
    rag = FakeRag(ingest_exc=RuntimeError("bigquery down"))
    agent, _ = intake.make(rag)
    with caplog.at_level(logging.ERROR):
        doc = await _run(agent)

    (prompt,) = intake.prompts
    assert FULL_TEXT[:4000] in prompt
    assert "TAIL-BEYOND" not in prompt  # truncated at 4000 chars
    assert RETRIEVED not in prompt
    assert rag.retrieved == []  # retrieval is skipped once ingest raised
    assert "RAG indexing/retrieval failed" in caplog.text
    assert doc.doc_type == "order_form"  # case still processed


async def test_falls_back_to_truncated_ocr_when_retrieval_fails(intake, caplog):
    rag = FakeRag(retrieve_exc=RuntimeError("embedding quota exceeded"))
    agent, _ = intake.make(rag)
    with caplog.at_level(logging.ERROR):
        doc = await _run(agent)

    assert rag.ingested  # indexing was attempted first
    (prompt,) = intake.prompts
    assert FULL_TEXT[:4000] in prompt
    assert "TAIL-BEYOND" not in prompt
    assert "RAG indexing/retrieval failed" in caplog.text
    assert doc.doc_type == "order_form"


@pytest.mark.parametrize("empty", ["", None])
async def test_falls_back_when_retrieval_returns_nothing(intake, empty):
    agent, _ = intake.make(FakeRag(context=empty))
    await _run(agent)

    (prompt,) = intake.prompts
    assert FULL_TEXT[:4000] in prompt
    assert "TAIL-BEYOND" not in prompt


async def test_fallback_still_builds_document_and_audits(intake):
    agent, audit = intake.make(FakeRag(ingest_exc=RuntimeError("boom")))
    doc = await _run(agent)

    assert doc.doc_id == "order.pdf"
    assert doc.extracted_fields == {"customer_name": "Acme"}
    assert doc.doubtful_fields == ["end_date"]
    (event,) = audit.events
    assert event["case_id"] == "case-1"
    assert event["action"] == "document_extracted"
    assert event["details"] == {"doc_type": "order_form", "doubtful_count": 1}


async def test_exception_types_are_not_special_cased(intake):
    # Any Exception subclass (not just RuntimeError) must trigger the fallback.
    agent, _ = intake.make(FakeRag(ingest_exc=ConnectionError("network")))
    await _run(agent)
    assert FULL_TEXT[:4000] in intake.prompts[0]


# ── what the model returns ───────────────────────────────────────────────────

async def test_fenced_json_from_the_model_is_accepted(intake):
    intake.reply["text"] = "```json\n" + json.dumps(
        {"doc_type": "pricing_sheet", "extracted_fields": {"seats": 5}, "doubtful_fields": []}
    ) + "\n```"
    agent, _ = intake.make(FakeRag())
    doc = await _run(agent)
    assert doc.doc_type == "pricing_sheet" and doc.extracted_fields == {"seats": 5}


async def test_an_unreadable_answer_fails_the_upload_instead_of_saving_an_empty_document(intake):
    from gws_ssm.llm import LlmOutputError

    intake.reply["text"] = "Sorry, I can't help with that."
    agent, audit = intake.make(FakeRag())
    with pytest.raises(LlmOutputError):
        await _run(agent)
    assert audit.events == []        # nothing is recorded as extracted


@pytest.mark.parametrize("reply", ["", "   ", "[1, 2]", '"just a string"'])
async def test_empty_or_non_object_answers_also_fail(intake, reply):
    from gws_ssm.llm import LlmOutputError

    intake.reply["text"] = reply
    agent, _ = intake.make(FakeRag())
    with pytest.raises(LlmOutputError):
        await _run(agent)


async def test_wrong_types_in_the_answer_are_ignored_not_crashed_on(intake):
    intake.reply["text"] = json.dumps({
        "doc_type": "napkin_sketch",             # not one of the known types
        "extracted_fields": ["not", "a", "dict"],
        "doubtful_fields": ["end_date", 5, None, {"x": 1}],
    })
    agent, _ = intake.make(FakeRag())
    doc = await _run(agent)
    assert doc.doc_type == "supporting"
    assert doc.extracted_fields == {}
    assert doc.doubtful_fields == ["end_date"]


async def test_missing_keys_use_safe_defaults(intake):
    intake.reply["text"] = "{}"
    agent, _ = intake.make(FakeRag())
    doc = await _run(agent)
    assert (doc.doc_type, doc.extracted_fields, doc.doubtful_fields) == ("supporting", {}, [])
