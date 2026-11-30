"""Live BigQuery test for the RAG store (fake embeddings, real BigQuery).

Opt-in: skipped unless RAG_LIVE_TEST=1. It creates a uniquely named throwaway table in an
existing dataset and drops it afterwards. No Vertex AI calls are made; vectors are hand-built.

    RAG_LIVE_TEST=1 GCP_PROJECT_ID=<sandbox-project> RAG_LIVE_BQ_DATASET=<existing-dataset> \
        pytest tests/integration -v

Authentication is Application Default Credentials (``gcloud auth application-default login``
or GOOGLE_APPLICATION_CREDENTIALS). The identity needs BigQuery job-user plus table create/
read/write/delete on the dataset.
"""

from __future__ import annotations

import os
import uuid

import pytest

from gws_ssm.config import get_settings
from gws_ssm.rag.chunker import Chunk
from gws_ssm.rag.store import ChunkStore

pytestmark = pytest.mark.skipif(
    os.environ.get("RAG_LIVE_TEST") != "1"
    or os.environ.get("GCP_PROJECT_ID", "test-project") == "test-project",  # conftest's dummy
    reason="set RAG_LIVE_TEST=1 and GCP_PROJECT_ID to run against real BigQuery",
)

DIM = 8


def vec(*hot: int) -> list[float]:
    """Unit-ish vector with 1.0 at the given positions."""
    v = [0.0] * DIM
    for i in hot:
        v[i] = 1.0
    return v


@pytest.fixture
def store(monkeypatch):
    table = f"rag_chunks_test_{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("BQ_RAG_TABLE", table)
    if os.environ.get("RAG_LIVE_BQ_DATASET"):
        monkeypatch.setenv("BQ_DATASET", os.environ["RAG_LIVE_BQ_DATASET"])
    get_settings.cache_clear()
    s = ChunkStore()
    yield s
    try:
        s._client.delete_table(s._table_id, not_found_ok=True)
    finally:
        get_settings.cache_clear()


def chunk(cid: str, doc: str = "order.pdf", page: int = 1, text: str = "t", conf: float = 0.9):
    return Chunk(cid, doc, page, text, conf)


async def test_table_is_created_with_expected_schema(store):
    await store.upsert("case-1", [chunk("c1")], [vec(0)])
    table = store._client.get_table(store._table_id)
    fields = {f.name: (f.field_type, f.mode) for f in table.schema}
    assert fields["embedding"] == ("FLOAT", "REPEATED")
    assert fields["case_id"] == ("STRING", "REQUIRED")
    assert fields["min_confidence"][0] == "FLOAT"
    assert table.num_rows == 1


async def test_vector_search_returns_nearest_chunks_in_order(store):
    chunks = [
        chunk("pricing", page=1, text="20% discount", conf=0.95),
        chunk("seats", page=2, text="500 seats", conf=0.6),
        chunk("dates", page=3, text="term ends 2027-01-31", conf=0.99),
    ]
    await store.upsert("case-1", chunks, [vec(0), vec(1), vec(2)])

    hits = await store.search("case-1", vec(1), top_k=3)

    assert len(hits) == 3
    assert hits[0].chunk_id == "seats"
    assert hits[0].distance == pytest.approx(0.0, abs=1e-6)  # identical direction
    assert hits[0].text == "500 seats"
    assert hits[0].page_number == 2
    assert hits[0].min_confidence == pytest.approx(0.6)
    assert [h.distance for h in hits] == sorted(h.distance for h in hits)


async def test_top_k_limits_results(store):
    chunks = [chunk(f"c{i}", page=i) for i in range(5)]
    await store.upsert("case-1", chunks, [vec(i % DIM, (i + 1) % DIM) for i in range(5)])
    hits = await store.search("case-1", vec(0, 1), top_k=2)
    assert len(hits) == 2


async def test_search_is_scoped_to_one_case(store):
    await store.upsert("case-A", [chunk("a1", text="from A")], [vec(3)])
    await store.upsert("case-B", [chunk("b1", text="from B")], [vec(3)])

    a_hits = await store.search("case-A", vec(3), top_k=5)
    b_hits = await store.search("case-B", vec(3), top_k=5)

    assert [h.chunk_id for h in a_hits] == ["a1"]
    assert [h.chunk_id for h in b_hits] == ["b1"]
    assert await store.search("case-C", vec(3), top_k=5) == []


async def test_reingest_replaces_the_documents_old_chunks(store):
    # First ingest, then immediately re-ingest the same doc. This is the load-job + DELETE
    # path that streaming inserts would break (rows in the streaming buffer can't be deleted).
    await store.upsert(
        "case-1",
        [chunk("old1", text="old one"), chunk("old2", page=2, text="old two")],
        [vec(0), vec(1)],
    )
    await store.upsert("case-1", [chunk("new1", text="new one")], [vec(0)])

    hits = await store.search("case-1", vec(0), top_k=10)
    assert [h.chunk_id for h in hits] == ["new1"]


async def test_reingest_leaves_other_documents_in_the_case_alone(store):
    await store.upsert("case-1", [chunk("p1", doc="pricing.pdf")], [vec(0)])
    await store.upsert("case-1", [chunk("o1", doc="order.pdf")], [vec(1)])
    await store.upsert("case-1", [chunk("o2", doc="order.pdf", text="v2")], [vec(1)])

    hits = await store.search("case-1", vec(0, 1), top_k=10)
    assert {h.chunk_id for h in hits} == {"p1", "o2"}


async def test_search_on_empty_case_returns_nothing(store):
    # Forces table creation via a no-op-safe path, then searches a case with no rows.
    await store.upsert("case-1", [chunk("c1")], [vec(0)])
    assert await store.search("nobody", vec(0), top_k=3) == []
