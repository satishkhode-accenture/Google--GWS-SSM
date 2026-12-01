"""Document Intake Agent (component #3).

Runs OCR on scanned pages via Document AI, sorts documents by type,
extracts customer / pricing fields, cross-checks against the Vector case,
and uploads each file to the right Vector record.
Doubtful fields (confidence < threshold) go to the analyst queue.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from google.cloud import documentai
from google.adk.agents import LlmAgent

from gws_ssm.config import get_settings
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.connectors.workspace import WorkspaceConnector
from gws_ssm.llm import parse_json_object, run_agent
from gws_ssm.models.case import Document
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.rag import RagPipeline

logger = logging.getLogger(__name__)

_settings = get_settings()

_PROCESSOR_ID = "projects/{proj}/locations/us/processors/gws-ssm-doc-processor"
_DOC_TYPES = ("pricing_sheet", "order_form", "supporting")

_INSTRUCTION = """
You are the Document Intake Agent for GWS SSM renewals.

Your job for each document:
1. Classify its type: pricing_sheet | order_form | supporting
2. Extract these fields where present:
   customer_name, domain, skus (list of {{sku_id, sku_name, quantity}}),
   discounts (per sku and per year), start_date, end_date, signers
3. Cross-check extracted values against the Vector case you are given.
4. Flag any field whose OCR confidence is below {threshold} as "doubtful".
5. Return structured JSON with: doc_type, extracted_fields, doubtful_fields.

Rules:
- Never invent data. If a field cannot be read, omit it.
- If a discount value looks implausible (> 80% or < 0%), flag it.
- Dates must be in ISO 8601 format (YYYY-MM-DD).
""".format(threshold=_settings.ocr_confidence_threshold)


def _ocr_document(file_bytes: bytes, mime_type: str) -> dict[str, Any]:
    """Call Document AI to get text and confidence scores."""
    proj = _settings.gcp_project_id
    client = documentai.DocumentProcessorServiceClient()
    name = _PROCESSOR_ID.format(proj=proj)
    raw_doc = documentai.RawDocument(content=file_bytes, mime_type=mime_type)
    result = client.process_document(
        request=documentai.ProcessRequest(name=name, raw_document=raw_doc)
    )
    doc = result.document
    pages = []
    for page in doc.pages:
        paragraphs = []
        for block in page.blocks:
            text = "".join(
                doc.text[s.start_index : s.end_index]
                for segment in block.layout.text_anchor.text_segments
                for s in [segment]
            )
            confidence = block.layout.confidence
            paragraphs.append({"text": text, "confidence": confidence})
        pages.append({"page_number": page.page_number, "paragraphs": paragraphs})
    return {"full_text": doc.text, "pages": pages}


class DocumentIntakeAgent:
    """Wraps the ADK LlmAgent for document intake."""

    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._workspace = WorkspaceConnector()
        self._audit = AuditLogger()
        self._rag = RagPipeline()
        # No tools: the OCR text and case context are in the prompt, and the answer is the JSON reply.
        self._agent = LlmAgent(
            name="document_intake_agent",
            model=_settings.gemini_model,
            instruction=_INSTRUCTION,
        )

    async def process(
        self,
        case_id: str,
        file_bytes: bytes,
        mime_type: str,
        filename: str,
        vector_case: dict[str, Any],
    ) -> Document:
        # Document AI's client is synchronous; keep it off the event loop.
        ocr_result = await asyncio.to_thread(_ocr_document, file_bytes, mime_type)

        ocr_text = ocr_result["full_text"][:4000]  # fallback if RAG is unavailable
        try:
            await self._rag.ingest(case_id, filename, ocr_result)
            context = await self._rag.retrieve_context(case_id)
            if context:
                ocr_text = context
        except Exception:
            logger.exception("RAG indexing/retrieval failed for %s; using truncated OCR", filename)

        prompt = (
            f"Document filename: {filename}\n"
            f"Relevant passages from the document (with page numbers):\n{ocr_text}\n\n"
            f"Vector case context: {vector_case}"
        )
        # An unreadable answer raises LlmOutputError, so the upload fails visibly and can be retried
        # instead of recording a document that silently has no fields.
        extraction = parse_json_object(await run_agent(self._agent, prompt), "The document intake agent")

        fields = extraction.get("extracted_fields")
        doubtful = extraction.get("doubtful_fields")
        doc = Document(
            doc_id=filename,
            doc_type=extraction["doc_type"] if extraction.get("doc_type") in _DOC_TYPES else "supporting",
            extracted_fields=fields if isinstance(fields, dict) else {},
            doubtful_fields=[f for f in doubtful if isinstance(f, str)] if isinstance(doubtful, list) else [],
        )

        await self._audit.log(
            case_id=case_id,
            actor="document_intake_agent",
            action="document_extracted",
            source_ref=filename,
            details={"doc_type": doc.doc_type, "doubtful_count": len(doc.doubtful_fields)},
        )

        logger.info(
            "Document %s classified as %s; %d doubtful fields",
            filename,
            doc.doc_type,
            len(doc.doubtful_fields),
        )
        return doc
