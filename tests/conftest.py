"""Shared test setup.

The RAG modules import Vertex AI and BigQuery at module level. The tests never talk to
GCP, so when those SDKs are not installed we register minimal stand-ins that mirror the
attributes the code (and the assertions) rely on. If the real SDKs are installed they are
used as-is.
"""

from __future__ import annotations

import os
import sys
import types

os.environ.setdefault("GCP_PROJECT_ID", "test-project")


def _module(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


def _install_bigquery_stub() -> None:
    try:
        from google.cloud import bigquery  # noqa: F401

        return
    except ImportError:
        pass

    class SchemaField:
        def __init__(self, name: str, field_type: str, mode: str = "NULLABLE") -> None:
            self.name, self.field_type, self.mode = name, field_type, mode

    class Table:
        def __init__(self, table_id: str, schema: list[SchemaField] | None = None) -> None:
            self.table_id, self.schema = table_id, schema

    class ScalarQueryParameter:
        def __init__(self, name: str, type_: str, value: object) -> None:
            self.name, self.type_, self.value = name, type_, value

    class ArrayQueryParameter:
        def __init__(self, name: str, array_type: str, values: list[object]) -> None:
            self.name, self.array_type, self.values = name, array_type, values

    class QueryJobConfig:
        def __init__(self, query_parameters: list[object] | None = None) -> None:
            self.query_parameters = query_parameters or []

    class LoadJobConfig:
        def __init__(self, schema: list[SchemaField] | None = None, write_disposition: str | None = None) -> None:
            self.schema, self.write_disposition = schema, write_disposition

    class WriteDisposition:
        WRITE_APPEND = "WRITE_APPEND"

    class Client:
        def __init__(self, *a: object, **k: object) -> None:  # pragma: no cover
            raise RuntimeError("bigquery.Client must be faked in tests")

    # Make sure the namespace packages exist without clobbering a real `google` package.
    google = sys.modules.get("google") or _module("google")
    cloud = sys.modules.get("google.cloud") or _module("google.cloud")
    bq = _module("google.cloud.bigquery")
    for obj in (
        SchemaField, Table, ScalarQueryParameter, ArrayQueryParameter,
        QueryJobConfig, LoadJobConfig, WriteDisposition, Client,
    ):
        setattr(bq, obj.__name__, obj)
    cloud.bigquery = bq  # type: ignore[attr-defined]
    google.cloud = cloud  # type: ignore[attr-defined]


def _install_vertexai_stub() -> None:
    try:
        import vertexai  # noqa: F401
        from vertexai.language_models import TextEmbeddingInput  # noqa: F401

        return
    except ImportError:
        pass

    class TextEmbeddingInput:
        def __init__(self, text: str, task_type: str) -> None:
            self.text, self.task_type = text, task_type

    class TextEmbeddingModel:
        @classmethod
        def from_pretrained(cls, name: str) -> TextEmbeddingModel:  # pragma: no cover
            raise RuntimeError("TextEmbeddingModel must be faked in tests")

    vertexai = _module("vertexai")
    vertexai.init = lambda **kw: None  # type: ignore[attr-defined]
    lm = _module("vertexai.language_models")
    lm.TextEmbeddingInput = TextEmbeddingInput  # type: ignore[attr-defined]
    lm.TextEmbeddingModel = TextEmbeddingModel  # type: ignore[attr-defined]
    vertexai.language_models = lm  # type: ignore[attr-defined]


_install_bigquery_stub()
_install_vertexai_stub()
