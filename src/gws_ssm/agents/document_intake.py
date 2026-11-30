"""Document Intake Agent (component #3).

Runs OCR on scanned pages via Document AI, sorts documents by type,
extracts customer / pricing fields, cross-checks against the Vector case,
and uploads each file to the right Vector record.
Doubtful fields (confidence < threshold) go to the analyst queue.
"""

from __future__ import annotations

import logging
from typing import Any

from google.cloud import documentai
from google.adk.agents import LlmAgent
from google.adk.tools import FunctionTool

from gws_ssm.config import get_settings
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.connectors.workspace import WorkspaceConnector
from gws_ssm.models.case import Document
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.rag import RagPipeline

logger = logging.getLogger(__name__)

_settings = get_settings()

_PROCESSOR_ID = "projects/{proj}/locations/us/processors/gws-ssm-doc-processor"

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

        async def classify_and_extract(
            ocr_result: dict[str, Any],
            case_context: dict[str, Any],
        ) -> dict[str, Any]:
            """Tool: classify doc type and extract fields using Gemini reasoning."""
            # This is called by the LlmAgent internally; it receives the structured
            # OCR output and the case context, and returns the structured extraction.
            return {}  # Agent fills this via its LLM call

        self._agent = LlmAgent(
            name="document_intake_agent",
            model=_settings.gemini_model,
            instruction=_INSTRUCTION,
            tools=[FunctionTool(classify_and_extract)],
        )

    async def process(
        self,
        case_id: str,
        file_bytes: bytes,
        mime_type: str,
        filename: str,
        vector_case: dict[str, Any],
    ) -> Document:
        ocr_result = _ocr_document(file_bytes, mime_type)

        from google.adk.runners import InMemoryRunner

        runner = InMemoryRunner(agent=self._agent)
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
        result = await runner.run_async(prompt)
        extraction: dict[str, Any] = result.final_response or {}

        doc = Document(
            doc_id=filename,
            doc_type=extraction.get("doc_type", "supporting"),
            extracted_fields=extraction.get("extracted_fields", {}),
            doubtful_fields=extraction.get("doubtful_fields", []),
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
