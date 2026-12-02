"""FastAPI application for Cloud Run.

Endpoints:
  POST /cases/scan          — trigger Opportunity Scanner (called by Cloud Scheduler)
  POST /cases/{id}/run      — advance a case one stage (called by Workflows or events)
  POST /cases/{id}/advance  — analyst confirms a human checkpoint and re-runs
  POST /cases/{id}/document — ingest a document from the intake form
  GET  /cases/{id}          — read state (for the analyst cockpit)
  GET  /review              — analyst review queue screen (see gws_ssm/review.py)
  GET  /health              — liveness probe
"""

from __future__ import annotations

import base64
import binascii
import logging
from contextlib import asynccontextmanager
from collections.abc import Callable
from typing import Any

import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from gws_ssm.config import get_settings
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.connectors.workspace import WorkspaceConnector
from gws_ssm.infra.firestore import StateStore
from gws_ssm.identity import Identity, build_authenticator, require_auth_for_live
from gws_ssm.llm import LlmOutputError
from gws_ssm.orchestrator.renewal_orchestrator import RenewalOrchestrator
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import CaseConflictError, RenewalState
from gws_ssm.review import build_router
from gws_ssm.services.opportunity_scanner import OpportunityScanner

logging.basicConfig(level=get_settings().log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[type-arg]
    logger.info("GWS SSM Agentic service starting (shadow_mode=%s)", get_settings().shadow_mode)
    yield
    logger.info("GWS SSM Agentic service shutting down")


app = FastAPI(
    title="GWS SSM Renewals Agentic Service",
    version="0.1.0",
    lifespan=lifespan,
)

_scanner = OpportunityScanner()
_orchestrator = RenewalOrchestrator()
_store = StateStore()
_vector = VectorConnector()          # one shared HTTP client, not one per request
_intake: Any = None


def _get_intake() -> Any:
    """The document intake agent, built on first use (it loads the embedding model and clients)."""
    global _intake
    if _intake is None:
        from gws_ssm.agents.document_intake import DocumentIntakeAgent

        _intake = DocumentIntakeAgent()
    return _intake


_UPDATE_ATTEMPTS = 3


@app.exception_handler(CaseConflictError)
async def _case_conflict(request: Request, exc: CaseConflictError) -> JSONResponse:
    """Safety net: any save refused as stale answers 409, never a 500."""
    return JSONResponse(
        status_code=409,
        content={"detail": "This case was changed while you were working on it. Reload it and try again."},
    )


async def _update_case(case_id: str, change: Callable[[RenewalState], None]) -> RenewalState:
    """Load the case, apply ``change`` and save it, redoing all three if someone saved in between.

    ``change`` must be cheap and have no side effects, because it can run more than once. Slow work
    (reading a document, calling a model) belongs before this call, so its result is not lost to a retry.
    """
    for _ in range(_UPDATE_ATTEMPTS):
        state = await _store.load(case_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
        change(state)
        try:
            await _store.save(state)
            return state
        except CaseConflictError:
            logger.info("Case %s changed while updating it; retrying", case_id)
    raise CaseConflictError(f"Case {case_id} kept changing")


_settings = get_settings()
# Analysts (the review screens) must be signed in and on the allow-list; /advance is also called by
# Cloud Workflows, so it needs a valid sign-in but no allow-list.
_authenticate_analyst = build_authenticator(
    _settings.auth_mode, _settings.auth_audience,
    _settings.analyst_allowed_domains, _settings.analyst_allowed_emails,
)
_authenticate_any = build_authenticator(_settings.auth_mode, _settings.auth_audience)
require_auth_for_live(_settings.shadow_mode, _settings.auth_mode)
if _settings.auth_mode == "off":
    logger.warning("AUTH_MODE=off: the analyst email is whatever the client sends. Do not expose this service.")

app.include_router(
    build_router(
        _store,
        authenticate=_authenticate_analyst,
        run_case=_orchestrator.run_to_wait,
        submit_quote=_vector.submit_quote,
        post_update=WorkspaceConnector().send_chat_message,
    )
)


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


# ── Scanner (Cloud Scheduler trigger) ─────────────────────────────────────────

@app.post("/cases/scan", dependencies=[Depends(_authenticate_any)])
async def scan_cases(background_tasks: BackgroundTasks) -> dict[str, Any]:
    """Find new renewal cases and open them in Firestore."""
    new_ids = await _scanner.scan()
    for case_id in new_ids:
        background_tasks.add_task(_orchestrator.run_to_wait, case_id)
    return {"new_cases": len(new_ids), "case_ids": new_ids}


# ── Case lifecycle ────────────────────────────────────────────────────────────

@app.post("/cases/{case_id}/run", dependencies=[Depends(_authenticate_any)])
async def run_case(case_id: str, background_tasks: BackgroundTasks) -> dict[str, str]:
    """Advance the case one stage (called by Cloud Workflows or event triggers)."""
    state = await _store.load(case_id)
    if state is None:
        raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
    background_tasks.add_task(_orchestrator.run, case_id)
    return {"status": "queued", "case_id": case_id, "stage": state.stage}


class AdvancePayload(BaseModel):
    resolution: dict[str, Any] = {}
    analyst_email: str = ""


@app.post("/cases/{case_id}/advance")
async def advance_case(
    case_id: str,
    payload: AdvancePayload,
    background_tasks: BackgroundTasks,
    identity: Identity = Depends(_authenticate_any),
) -> dict[str, Any]:
    """Bulk-resolve every open checkpoint and continue (used by Cloud Workflows / legacy clients).

    The review screen resolves one checkpoint at a time instead:
    POST /cases/{id}/checkpoints/{checkpoint_id}/resolve.
    """
    by = identity.attribute(payload.analyst_email)

    def change(state: RenewalState) -> None:
        state.resolve_all_checkpoints(by=by)
        if payload.resolution:
            state.case.metadata.update(payload.resolution)
        state.add_audit("analyst", "checkpoint_resolved", details={"by": by, "verified": identity.verified})

    state = await _update_case(case_id, change)
    background_tasks.add_task(_orchestrator.run_to_wait, case_id)
    return {"status": "advancing", "case_id": case_id, "stage": state.stage}


class DocumentPayload(BaseModel):
    filename: str
    mime_type: str
    content_base64: str  # base64-encoded file bytes


@app.post("/cases/{case_id}/document", dependencies=[Depends(_authenticate_any)])
async def ingest_document(case_id: str, payload: DocumentPayload) -> dict[str, Any]:
    """Ingest a document and run the Document Intake Agent."""
    state = await _store.load(case_id)
    if state is None:
        raise HTTPException(status_code=404, detail=f"Case {case_id} not found")

    try:
        file_bytes = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="content_base64 is not valid base64") from None
    if not file_bytes:
        raise HTTPException(status_code=422, detail="The document is empty")

    raw_case = await _vector.get_case(case_id)
    try:
        doc = await _get_intake().process(
            case_id=case_id,
            file_bytes=file_bytes,
            mime_type=payload.mime_type,
            filename=payload.filename,
            vector_case=raw_case,
        )
    except LlmOutputError as exc:
        logger.warning("Case %s: intake could not read %s: %s", case_id, payload.filename, exc)
        raise HTTPException(
            status_code=502,
            detail="The document could not be read automatically. Nothing was saved; try uploading it again.",
        ) from exc

    # Reading the document took a while, so the case may have changed since it was loaded above:
    # apply the result to a fresh copy rather than saving the old one back.
    def attach(state: RenewalState) -> None:
        # Uploading the same file again replaces it (its indexed text is replaced too).
        state.case.documents = [d for d in state.case.documents if d.doc_id != doc.doc_id] + [doc]
        if doc.doubtful_fields:
            state.add_checkpoint(
                CheckpointType.FIELD_REVIEW,
                f"Review {len(doc.doubtful_fields)} doubtful field(s) in {payload.filename}",
                key=payload.filename,
            )

    await _update_case(case_id, attach)
    return {
        "doc_type": doc.doc_type,
        "doubtful_fields": doc.doubtful_fields,
        "extracted_fields": doc.extracted_fields,
    }


# ── State read (analyst cockpit) ──────────────────────────────────────────────

@app.get("/cases/{case_id}", dependencies=[Depends(_authenticate_any)])
async def get_case(case_id: str) -> dict[str, Any]:
    state = await _store.load(case_id)
    if state is None:
        raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
    return state.model_dump(mode="json")


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=False)
