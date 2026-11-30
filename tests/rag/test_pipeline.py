from __future__ import annotations

from gws_ssm.config import get_settings
from gws_ssm.rag.pipeline import DEFAULT_INTAKE_QUERIES, RagPipeline
from gws_ssm.rag.store import Hit


class FakeEmbedder:
    def __init__(self) -> None:
        self.doc_texts: list[str] = []
        self.queries: list[str] = []

    async def embed_documents(self, texts):
        self.doc_texts.extend(texts)
        return [[float(i)] for i, _ in enumerate(texts)]

    async def embed_query(self, text):
        self.queries.append(text)
        return [0.0]


class FakeStore:
    def __init__(self, hits_by_call: list[list[Hit]] | None = None) -> None:
        self.upserts: list[tuple] = []
        self.searches: list[tuple] = []
        self._hits = hits_by_call or []

    async def upsert(self, case_id, chunks, vectors):
        self.upserts.append((case_id, chunks, vectors))

    async def search(self, case_id, vec, top_k):
        self.searches.append((case_id, vec, top_k))
        i = len(self.searches) - 1
        return self._hits[i] if i < len(self._hits) else []


def _pipeline(store: FakeStore, embedder: FakeEmbedder | None = None) -> RagPipeline:
    p = RagPipeline.__new__(RagPipeline)
    p._settings = get_settings()
    p._embedder = embedder or FakeEmbedder()
    p._store = store
    return p


def _hit(cid, doc="a.pdf", page=1, text="t", conf=1.0, dist=0.1) -> Hit:
    return Hit(cid, doc, page, text, conf, dist)


OCR = {
    "pages": [
        {"page_number": 1, "paragraphs": [{"text": "Acme Corp order", "confidence": 0.99}]},
        {"page_number": 2, "paragraphs": [{"text": "500 seats, 20% discount", "confidence": 0.9}]},
    ]
}


async def test_ingest_embeds_chunk_text_and_stores_vectors():
    emb, store = FakeEmbedder(), FakeStore()
    n = await _pipeline(store, emb).ingest("case-1", "order.pdf", OCR)

    assert n == 2
    assert emb.doc_texts == ["Acme Corp order", "500 seats, 20% discount"]
    assert len(store.upserts) == 1
    case_id, chunks, vectors = store.upserts[0]
    assert case_id == "case-1"
    assert [c.doc_id for c in chunks] == ["order.pdf", "order.pdf"]
    assert [c.page_number for c in chunks] == [1, 2]
    assert len(vectors) == len(chunks)


async def test_ingest_of_empty_document_skips_embedding_and_storage():
    emb, store = FakeEmbedder(), FakeStore()
    assert await _pipeline(store, emb).ingest("case-1", "blank.pdf", {"pages": []}) == 0
    assert emb.doc_texts == []
    assert store.upserts == []


async def test_retrieve_embeds_query_and_uses_configured_top_k():
    emb, store = FakeEmbedder(), FakeStore()
    p = _pipeline(store, emb)
    await p.retrieve("case-1", "discounts")
    assert emb.queries == ["discounts"]
    assert store.searches == [("case-1", [0.0], p._settings.rag_top_k)]

    await p.retrieve("case-1", "discounts", top_k=9)
    assert store.searches[-1][2] == 9


async def test_retrieve_context_runs_all_default_queries():
    emb, store = FakeEmbedder(), FakeStore()
    await _pipeline(store, emb).retrieve_context("case-1")
    assert emb.queries == DEFAULT_INTAKE_QUERIES
    assert len(store.searches) == len(DEFAULT_INTAKE_QUERIES)


async def test_retrieve_context_uses_custom_queries():
    emb, store = FakeEmbedder(), FakeStore()
    await _pipeline(store, emb).retrieve_context("case-1", queries=["only this"])
    assert emb.queries == ["only this"]


async def test_retrieve_context_with_no_hits_is_empty_string():
    assert await _pipeline(FakeStore()).retrieve_context("case-1") == ""


async def test_retrieve_context_dedupes_chunks_across_queries():
    store = FakeStore([[_hit("c1", text="shared", dist=0.4)], [_hit("c1", text="shared", dist=0.1)]])
    ctx = await _pipeline(store).retrieve_context("case-1", queries=["q1", "q2"])
    assert ctx.count("shared") == 1


async def test_retrieve_context_orders_by_document_and_page():
    store = FakeStore(
        [[
            _hit("c3", doc="b.pdf", page=1, text="third"),
            _hit("c2", doc="a.pdf", page=2, text="second"),
            _hit("c1", doc="a.pdf", page=1, text="first"),
        ]]
    )
    ctx = await _pipeline(store).retrieve_context("case-1", queries=["q"])
    assert ctx.index("first") < ctx.index("second") < ctx.index("third")
    assert "--- a.pdf p.1 ---" in ctx


async def test_retrieve_context_flags_low_confidence_passages():
    threshold = get_settings().ocr_confidence_threshold
    store = FakeStore(
        [[
            _hit("ok", page=1, text="clear", conf=threshold),
            _hit("bad", page=2, text="smudged", conf=threshold - 0.01),
        ]]
    )
    ctx = await _pipeline(store).retrieve_context("case-1", queries=["q"])
    assert "p.1 ---" in ctx  # exactly at threshold is not flagged
    assert "p.2 [LOW OCR CONFIDENCE] ---" in ctx
    assert ctx.count("LOW OCR CONFIDENCE") == 1


async def test_retrieve_context_respects_max_chars_budget():
    hits = [_hit(f"c{i}", page=i, text="x" * 100) for i in range(1, 6)]
    ctx = await _pipeline(FakeStore([hits])).retrieve_context(
        "case-1", queries=["q"], max_chars=300
    )
    assert ctx.count("x" * 100) == 2
    assert "p.3" not in ctx
