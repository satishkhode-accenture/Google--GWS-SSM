from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from gws_ssm.rag.chunker import Chunk
from gws_ssm.rag.store import ChunkStore, Hit

TABLE = "test-project.gws_ssm_audit.rag_chunks"


def _store(client: MagicMock) -> ChunkStore:
    s = ChunkStore.__new__(ChunkStore)
    s._client = client
    s._table_id = TABLE
    s._ensured = False
    return s


def _chunks() -> list[Chunk]:
    return [
        Chunk("c1", "order.pdf", 1, "text one", 0.9),
        Chunk("c2", "order.pdf", 2, "text two", 0.6),
    ]


def _params(job_config) -> dict:
    out = {}
    for p in job_config.query_parameters:
        out[p.name] = p.values if hasattr(p, "values") else p.value
    return out


async def test_upsert_deletes_old_chunks_then_loads_rows():
    client = MagicMock()
    await _store(client).upsert("case-1", _chunks(), [[0.1, 0.2], [0.3, 0.4]])

    # Old chunks for the same case + docs are removed first.
    sql = client.query.call_args.args[0]
    assert "DELETE FROM" in sql and TABLE in sql
    assert _params(client.query.call_args.kwargs["job_config"]) == {
        "case_id": "case-1",
        "docs": ["order.pdf"],
    }

    rows = client.load_table_from_json.call_args.args[0]
    assert client.load_table_from_json.call_args.args[1] == TABLE
    assert [r["chunk_id"] for r in rows] == ["c1", "c2"]
    assert all(r["case_id"] == "case-1" for r in rows)
    assert rows[1]["embedding"] == [0.3, 0.4]
    assert rows[1]["page_number"] == 2
    assert rows[1]["min_confidence"] == pytest.approx(0.6)
    client.load_table_from_json.return_value.result.assert_called_once()


async def test_upsert_uses_load_job_not_streaming_insert():
    client = MagicMock()
    await _store(client).upsert("case-1", _chunks(), [[0.1], [0.2]])
    client.insert_rows_json.assert_not_called()


async def test_upsert_dedupes_doc_ids_in_delete():
    client = MagicMock()
    chunks = [
        Chunk("a", "d2.pdf", 1, "t", 1.0),
        Chunk("b", "d1.pdf", 1, "t", 1.0),
        Chunk("c", "d2.pdf", 2, "t", 1.0),
    ]
    await _store(client).upsert("case-1", chunks, [[0.0]] * 3)
    assert _params(client.query.call_args.kwargs["job_config"])["docs"] == ["d1.pdf", "d2.pdf"]


async def test_upsert_with_no_chunks_does_nothing():
    client = MagicMock()
    await _store(client).upsert("case-1", [], [])
    client.query.assert_not_called()
    client.load_table_from_json.assert_not_called()
    client.create_table.assert_not_called()


async def test_upsert_rejects_mismatched_vector_count():
    client = MagicMock()
    with pytest.raises(ValueError):
        await _store(client).upsert("case-1", _chunks(), [[0.1]])


async def test_table_is_created_once():
    client = MagicMock()
    store = _store(client)
    await store.upsert("case-1", _chunks(), [[0.1], [0.2]])
    await store.search("case-1", [0.1], 3)
    client.create_table.assert_called_once()
    assert client.create_table.call_args.kwargs == {"exists_ok": True}


async def test_search_scopes_to_case_and_maps_hits():
    client = MagicMock()
    client.query.return_value.result.return_value = [
        {
            "chunk_id": "c1", "doc_id": "order.pdf", "page_number": 1,
            "text": "t1", "min_confidence": 0.9, "distance": 0.12,
        },
        {
            "chunk_id": "c2", "doc_id": "order.pdf", "page_number": 2,
            "text": "t2", "min_confidence": 0.5, "distance": 0.34,
        },
    ]
    hits = await _store(client).search("case-9", [0.5, 0.5], top_k=2)

    sql = client.query.call_args.args[0]
    assert "VECTOR_SEARCH" in sql
    assert "WHERE case_id = @case_id" in sql
    assert "'COSINE'" in sql
    assert _params(client.query.call_args.kwargs["job_config"]) == {
        "case_id": "case-9",
        "q": [0.5, 0.5],
        "k": 2,
    }
    assert hits == [
        Hit("c1", "order.pdf", 1, "t1", 0.9, 0.12),
        Hit("c2", "order.pdf", 2, "t2", 0.5, 0.34),
    ]


async def test_search_with_no_results_returns_empty_list():
    client = MagicMock()
    client.query.return_value.result.return_value = []
    assert await _store(client).search("case-1", [0.1], 4) == []
