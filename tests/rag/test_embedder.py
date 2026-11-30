from __future__ import annotations

from types import SimpleNamespace

from gws_ssm.rag.embedder import _BATCH, Embedder


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[tuple[list, int]] = []

    def get_embeddings(self, inputs, output_dimensionality):
        self.calls.append((inputs, output_dimensionality))
        # Encode each text's length so ordering can be verified.
        return [SimpleNamespace(values=[float(len(i.text))]) for i in inputs]


def _embedder(model: FakeModel) -> Embedder:
    e = Embedder.__new__(Embedder)
    e._model = model
    e._dim = 768
    return e


async def test_embed_documents_batches_and_preserves_order():
    model = FakeModel()
    texts = ["x" * n for n in range(1, 2 * _BATCH + 6)]  # 37 texts -> 3 batches
    vecs = await _embedder(model).embed_documents(texts)

    assert [len(inputs) for inputs, _ in model.calls] == [_BATCH, _BATCH, 5]
    assert vecs == [[float(len(t))] for t in texts]


async def test_embed_documents_uses_document_task_and_dimensions():
    model = FakeModel()
    await _embedder(model).embed_documents(["a", "b"])
    inputs, dim = model.calls[0]
    assert {i.task_type for i in inputs} == {"RETRIEVAL_DOCUMENT"}
    assert dim == 768


async def test_embed_documents_empty_makes_no_calls():
    model = FakeModel()
    assert await _embedder(model).embed_documents([]) == []
    assert model.calls == []


async def test_embed_query_uses_query_task():
    model = FakeModel()
    vec = await _embedder(model).embed_query("hello")
    inputs, _ = model.calls[0]
    assert vec == [5.0]
    assert [i.task_type for i in inputs] == ["RETRIEVAL_QUERY"]
