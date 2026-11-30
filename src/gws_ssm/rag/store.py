"""BigQuery-backed vector store (uses BigQuery VECTOR_SEARCH)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from google.cloud import bigquery

from gws_ssm.config import get_settings
from gws_ssm.rag.chunker import Chunk

logger = logging.getLogger(__name__)

_SCHEMA = [
    bigquery.SchemaField("chunk_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("case_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("doc_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("page_number", "INT64"),
    bigquery.SchemaField("text", "STRING"),
    bigquery.SchemaField("min_confidence", "FLOAT64"),
    bigquery.SchemaField("embedding", "FLOAT64", mode="REPEATED"),
    bigquery.SchemaField("created_at", "TIMESTAMP"),
]


@dataclass(frozen=True)
class Hit:
    chunk_id: str
    doc_id: str
    page_number: int
    text: str
    min_confidence: float
    distance: float


class ChunkStore:
    def __init__(self) -> None:
        s = get_settings()
        self._client = bigquery.Client(project=s.gcp_project_id)
        self._table_id = f"{s.gcp_project_id}.{s.bq_dataset}.{s.bq_rag_table}"
        self._ensured = False

    def _ensure_table(self) -> None:
        if self._ensured:
            return
        self._client.create_table(bigquery.Table(self._table_id, schema=_SCHEMA), exists_ok=True)
        self._ensured = True

    def _upsert_sync(self, case_id: str, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        self._ensure_table()
        doc_ids = sorted({c.doc_id for c in chunks})
        # Re-ingesting a document replaces its old chunks. Note: rows written by the
        # streaming API sit in the streaming buffer and cannot be DELETEd for a while,
        # so we use a load job (not insert_rows_json) to avoid that restriction.
        self._client.query(
            f"DELETE FROM `{self._table_id}` WHERE case_id = @case_id AND doc_id IN UNNEST(@docs)",
            job_config=bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("case_id", "STRING", case_id),
                    bigquery.ArrayQueryParameter("docs", "STRING", doc_ids),
                ]
            ),
        ).result()

        now = datetime.now(timezone.utc).isoformat()
        rows = [
            {
                "chunk_id": c.chunk_id,
                "case_id": case_id,
                "doc_id": c.doc_id,
                "page_number": c.page_number,
                "text": c.text,
                "min_confidence": c.min_confidence,
                "embedding": v,
                "created_at": now,
            }
            for c, v in zip(chunks, vectors, strict=True)
        ]
        job = self._client.load_table_from_json(
            rows,
            self._table_id,
            job_config=bigquery.LoadJobConfig(
                schema=_SCHEMA, write_disposition=bigquery.WriteDisposition.WRITE_APPEND
            ),
        )
        job.result()

    async def upsert(self, case_id: str, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        if not chunks:
            return
        await asyncio.to_thread(self._upsert_sync, case_id, chunks, vectors)
        logger.info("Indexed %d chunks for case %s", len(chunks), case_id)

    def _search_sync(self, case_id: str, query_vec: list[float], top_k: int) -> list[Hit]:
        self._ensure_table()
        sql = f"""
        SELECT base.chunk_id, base.doc_id, base.page_number, base.text,
               base.min_confidence, distance
        FROM VECTOR_SEARCH(
          (SELECT * FROM `{self._table_id}` WHERE case_id = @case_id),
          'embedding',
          (SELECT @q AS embedding),
          top_k => @k,
          distance_type => 'COSINE'
        )
        ORDER BY distance
        """
        rows = self._client.query(
            sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("case_id", "STRING", case_id),
                    bigquery.ArrayQueryParameter("q", "FLOAT64", query_vec),
                    bigquery.ScalarQueryParameter("k", "INT64", top_k),
                ]
            ),
        ).result()
        return [
            Hit(
                r["chunk_id"],
                r["doc_id"],
                r["page_number"],
                r["text"],
                r["min_confidence"],
                r["distance"],
            )
            for r in rows
        ]

    async def search(self, case_id: str, query_vec: list[float], top_k: int) -> list[Hit]:
        return await asyncio.to_thread(self._search_sync, case_id, query_vec, top_k)
