"""Vertex AI text embeddings."""

from __future__ import annotations

import asyncio
import logging

import vertexai
from tenacity import retry, stop_after_attempt, wait_exponential
from vertexai.language_models import TextEmbeddingInput, TextEmbeddingModel

from gws_ssm.config import get_settings

logger = logging.getLogger(__name__)

_BATCH = 16  # keeps each request well under the per-call token limit


class Embedder:
    def __init__(self) -> None:
        s = get_settings()
        vertexai.init(project=s.gcp_project_id, location=s.vertex_ai_location)
        self._model = TextEmbeddingModel.from_pretrained(s.embedding_model)
        self._dim = s.embedding_dimensions

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    def _embed_sync(self, texts: list[str], task: str) -> list[list[float]]:
        inputs = [TextEmbeddingInput(t, task) for t in texts]
        results = self._model.get_embeddings(inputs, output_dimensionality=self._dim)
        return [list(r.values) for r in results]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), _BATCH):
            batch = texts[i : i + _BATCH]
            out.extend(await asyncio.to_thread(self._embed_sync, batch, "RETRIEVAL_DOCUMENT"))
        return out

    async def embed_query(self, text: str) -> list[float]:
        vecs = await asyncio.to_thread(self._embed_sync, [text], "RETRIEVAL_QUERY")
        return vecs[0]
