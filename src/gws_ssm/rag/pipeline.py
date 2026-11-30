"""RAG pipeline: OCR result -> chunks -> embeddings -> BigQuery -> retrieval."""

from __future__ import annotations

import logging
from typing import Any

from gws_ssm.config import get_settings
from gws_ssm.rag.chunker import chunk_ocr_result
from gws_ssm.rag.embedder import Embedder
from gws_ssm.rag.store import ChunkStore, Hit

logger = logging.getLogger(__name__)

# Queries that surface the passages the Document Intake Agent needs.
DEFAULT_INTAKE_QUERIES = [
    "customer name, company, domain and signers",
    "SKUs, product names and quantities or seat counts",
    "discounts and pricing per SKU and per year",
    "contract start date, end date and term length",
    "order form terms, billing frequency and payment terms",
]


class RagPipeline:
    def __init__(self) -> None:
        self._settings = get_settings()
        self._embedder = Embedder()
        self._store = ChunkStore()

    async def ingest(self, case_id: str, doc_id: str, ocr_result: dict[str, Any]) -> int:
        """Chunk, embed and index one document. Returns the number of chunks stored."""
        chunks = chunk_ocr_result(
            doc_id,
            ocr_result,
            max_chars=self._settings.rag_chunk_chars,
            overlap_chars=self._settings.rag_chunk_overlap,
        )
        if not chunks:
            return 0
        vectors = await self._embedder.embed_documents([c.text for c in chunks])
        await self._store.upsert(case_id, chunks, vectors)
        return len(chunks)

    async def retrieve(self, case_id: str, query: str, top_k: int | None = None) -> list[Hit]:
        qvec = await self._embedder.embed_query(query)
        return await self._store.search(case_id, qvec, top_k or self._settings.rag_top_k)

    async def retrieve_context(
        self,
        case_id: str,
        queries: list[str] | None = None,
        max_chars: int = 6000,
    ) -> str:
        """Run several queries, de-duplicate hits, and return a prompt-ready context string."""
        best: dict[str, Hit] = {}
        for q in queries or DEFAULT_INTAKE_QUERIES:
            for hit in await self.retrieve(case_id, q):
                prev = best.get(hit.chunk_id)
                if prev is None or hit.distance < prev.distance:
                    best[hit.chunk_id] = hit

        # Present in document order so the model reads the passages coherently.
        ordered = sorted(best.values(), key=lambda h: (h.doc_id, h.page_number, h.chunk_id))
        parts: list[str] = []
        used = 0
        for h in ordered:
            flag = " [LOW OCR CONFIDENCE]" if h.min_confidence < self._settings.ocr_confidence_threshold else ""
            block = f"--- {h.doc_id} p.{h.page_number}{flag} ---\n{h.text}"
            if used + len(block) > max_chars:
                break
            parts.append(block)
            used += len(block)
        return "\n\n".join(parts)
