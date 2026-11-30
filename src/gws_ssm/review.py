"""Analyst review queue: API + screen.

Routes (mounted by ``main.py``):
  GET  /review                       the review queue screen (static HTML)
  GET  /review/queue                 cases waiting on an analyst, oldest first
  POST /cases/{id}/documents/review  confirm / correct a document's doubtful fields

Continuing a case after review reuses the existing ``POST /cases/{id}/advance``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from gws_ssm.models.renewal_state import RenewalState

_PAGE = Path(__file__).parent / "static" / "review.html"


class _Store(Protocol):
    async def load(self, case_id: str) -> RenewalState | None: ...
    async def save(self, state: RenewalState) -> None: ...
    async def list_with_pending(self) -> list[RenewalState]: ...


def needs_review(state: RenewalState) -> bool:
    return bool(state.analyst_pending_items) or any(
        d.doubtful_fields for d in state.case.documents
    )


def queue_item(state: RenewalState) -> dict[str, Any]:
    """Flatten a case into what the review screen needs."""
    docs = []
    for d in state.case.documents:
        docs.append(
            {
                "doc_id": d.doc_id,
                "doc_type": d.doc_type,
                "ocr_confidence": d.ocr_confidence,
                "extracted_fields": d.extracted_fields,
                "doubtful": [
                    {"field": f, "value": d.extracted_fields.get(f), "present": f in d.extracted_fields}
                    for f in d.doubtful_fields
                ],
            }
        )
    return {
        "case_id": state.case_id,
        "customer_name": state.case.customer_name,
        "domain": state.case.domain,
        "stage": str(state.stage),
        "status": str(state.case.status),
        "channel": str(state.case.channel),
        "vector_case_url": state.case.vector_case_url,
        "updated_at": state.updated_at.isoformat(),
        "pending_items": list(state.analyst_pending_items),
        "doubtful_count": sum(len(d.doubtful_fields) for d in state.case.documents),
        "documents": docs,
    }


class ReviewPayload(BaseModel):
    doc_id: str
    corrections: dict[str, Any] = Field(default_factory=dict)  # field -> corrected value
    confirmed: list[str] = Field(default_factory=list)  # fields accepted as extracted
    analyst_email: str = ""


def apply_review(state: RenewalState, payload: ReviewPayload) -> dict[str, Any]:
    """Apply an analyst's decisions to one document. Mutates ``state``.

    Only fields currently flagged as doubtful can be reviewed. A field in ``corrections``
    gets the new value; a field in ``confirmed`` keeps what was extracted. Both are removed
    from ``doubtful_fields``. When a document has no doubtful fields left, the automatic
    "Review ..." pending item that names it is dropped.
    """
    doc = next((d for d in state.case.documents if d.doc_id == payload.doc_id), None)
    if doc is None:
        raise KeyError(f"Document {payload.doc_id!r} not found on case {state.case_id}")

    decided = set(payload.corrections) | set(payload.confirmed)
    unknown = decided - set(doc.doubtful_fields)
    if unknown:
        raise ValueError(f"Not flagged as doubtful: {sorted(unknown)}")
    if not decided:
        raise ValueError("Nothing to review: send corrections and/or confirmed fields")

    for field, value in payload.corrections.items():
        doc.extracted_fields[field] = value
    doc.doubtful_fields = [f for f in doc.doubtful_fields if f not in decided]

    if not doc.doubtful_fields:
        state.analyst_pending_items = [
            item
            for item in state.analyst_pending_items
            if not (item.startswith("Review") and doc.doc_id in item)
        ]

    state.add_audit(
        "analyst",
        "doubtful_fields_reviewed",
        source_ref=doc.doc_id,
        by=payload.analyst_email,
        corrected=sorted(payload.corrections),
        confirmed=sorted(payload.confirmed),
        remaining=len(doc.doubtful_fields),
    )
    return {"doc_id": doc.doc_id, "remaining_doubtful": list(doc.doubtful_fields)}


def build_router(store: _Store) -> APIRouter:
    router = APIRouter()

    @router.get("/review", include_in_schema=False)
    async def review_page() -> FileResponse:
        return FileResponse(_PAGE, media_type="text/html")

    @router.get("/review/queue")
    async def review_queue() -> dict[str, Any]:
        states = [s for s in await store.list_with_pending() if needs_review(s)]
        states.sort(key=lambda s: s.updated_at)  # longest-waiting first
        return {"count": len(states), "items": [queue_item(s) for s in states]}

    @router.post("/cases/{case_id}/documents/review")
    async def review_document(case_id: str, payload: ReviewPayload) -> dict[str, Any]:
        state = await store.load(case_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Case {case_id} not found")
        try:
            result = apply_review(state, payload)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e.args[0])) from e
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        await store.save(state)
        return {"case_id": case_id, **result, "pending_items": state.analyst_pending_items}

    return router
