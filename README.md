# GWS SSM Renewals – Agentic Automation

FastAPI service (Cloud Run) that automates Google Workspace renewal quote configuration using
Google ADK agents, Gemini, and GCP services. See [`main.py`](main.py) for the HTTP routes and
[`src/gws_ssm/agents/`](src/gws_ssm/agents/) for the agents.

This README covers the **RAG pipeline** used by the Document Intake Agent.

## What the RAG pipeline does

Renewal documents (pricing sheets, order forms) are scanned PDFs that are often longer than
fits comfortably in a prompt. Instead of sending Gemini the first 4000 characters of OCR text,
the Document Intake Agent now:

1. indexes the document's OCR text as embedded chunks in BigQuery, then
2. retrieves only the passages relevant to the fields it must extract
   (customer, SKUs, discounts, dates, terms), and
3. sends those passages, with page numbers and low-confidence warnings, to Gemini.

If indexing or retrieval fails, the agent falls back to the old behaviour (first 4000 OCR
characters), so a RAG outage never blocks a case.

## Flow

```
file bytes
   │  Document AI (OCR)                      agents/document_intake.py  _ocr_document()
   ▼
OCR result: pages → paragraphs (text + confidence)
   │  chunk_ocr_result()                     rag/chunker.py
   ▼
Chunks (≤1500 chars, 200 overlap, page-aware, min OCR confidence per chunk)
   │  Embedder.embed_documents()             rag/embedder.py   (Vertex AI text-embedding-005)
   ▼
Vectors (768-dim)
   │  ChunkStore.upsert()                    rag/store.py      (BigQuery table rag_chunks)
   ▼
                          ── index ──────────────────────────────────────────────
                          ── query ──────────────────────────────────────────────
5 intake queries → embed_query() → VECTOR_SEARCH (cosine, scoped to case_id, top-k each)
   │  RagPipeline.retrieve_context()         rag/pipeline.py
   ▼
Deduplicated passages in document/page order  →  prompt for the Gemini LlmAgent
```

## Modules

| File | Responsibility |
|---|---|
| [`rag/chunker.py`](src/gws_ssm/rag/chunker.py) | Packs OCR paragraphs into overlapping chunks. Never crosses a page boundary, so each chunk has an accurate page number. Hard-splits a single paragraph longer than the limit. Records the lowest OCR confidence in each chunk. Chunk IDs are `doc:page:index:sha1` and stable across runs. |
| [`rag/embedder.py`](src/gws_ssm/rag/embedder.py) | Vertex AI embeddings. Batches of 16, retries 3× with exponential backoff, runs the blocking SDK in a thread. Uses `RETRIEVAL_DOCUMENT` for chunks and `RETRIEVAL_QUERY` for queries. |
| [`rag/store.py`](src/gws_ssm/rag/store.py) | BigQuery storage and `VECTOR_SEARCH`. Creates the table on first use. |
| [`rag/pipeline.py`](src/gws_ssm/rag/pipeline.py) | `RagPipeline.ingest()` and `retrieve_context()` – the only API the agent uses. |

## Storage

Table: `<gcp_project_id>.<bq_dataset>.<bq_rag_table>` (default `gws_ssm_audit.rag_chunks`).

| Column | Type | Notes |
|---|---|---|
| `chunk_id` | STRING | Required |
| `case_id` | STRING | Required. Every search is filtered to one case. |
| `doc_id` | STRING | Required. The uploaded filename. |
| `page_number` | INT64 | |
| `text` | STRING | |
| `min_confidence` | FLOAT64 | Lowest OCR confidence among the chunk's paragraphs |
| `embedding` | FLOAT64, repeated | `embedding_dimensions` values |
| `created_at` | TIMESTAMP | |

Re-ingesting a document **replaces** its earlier chunks (delete by `case_id` + `doc_id`, then
load). Rows are written with a load job, not streaming inserts, because BigQuery does not allow
`DELETE` on rows still in the streaming buffer.

## Retrieval details

- `retrieve_context()` runs the queries in `DEFAULT_INTAKE_QUERIES` (customer/signers, SKUs and
  quantities, discounts, term dates, order terms/billing), each with `rag_top_k` results.
- Hits are deduplicated by `chunk_id` (best distance wins), then ordered by document and page so
  the model reads them coherently.
- Output is capped at `max_chars` (default 6000); passages beyond the budget are dropped.
- A passage whose `min_confidence` is below `ocr_confidence_threshold` is labelled
  `[LOW OCR CONFIDENCE]` so the model can mark those fields as doubtful.

## Configuration

Set via environment variables or `.env` (see [`config.py`](src/gws_ssm/config.py)):

| Setting | Default | Purpose |
|---|---|---|
| `bq_rag_table` | `rag_chunks` | Table name inside `bq_dataset` |
| `embedding_model` | `text-embedding-005` | Vertex AI embedding model |
| `embedding_dimensions` | `768` | Output vector size |
| `rag_chunk_chars` | `1500` | Max characters per chunk |
| `rag_chunk_overlap` | `200` | Characters carried into the next chunk |
| `rag_top_k` | `4` | Results per query |
| `ocr_confidence_threshold` | `0.85` | Below this, a passage is flagged |
| `vertex_ai_location` | `us-central1` | Vertex AI region |

Changing `embedding_model` or `embedding_dimensions` makes existing rows incompatible with new
query vectors. Re-ingest documents (or use a new `bq_rag_table`) after changing either.

## Required permissions

The Cloud Run service account needs Vertex AI user access (embeddings) and BigQuery access on
the dataset: create table, run queries, load and delete rows.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The tests need no GCP access: Vertex AI and BigQuery are faked. They live in
[`tests/rag/`](tests/rag/) (chunker, embedder, store, pipeline) and
[`tests/agents/`](tests/agents/test_document_intake_fallback.py) (fallback behaviour). If the
Vertex AI / BigQuery SDKs are not installed, `tests/conftest.py` registers lightweight stand-ins.

## Known limitations

- The `VECTOR_SEARCH` SQL and the BigQuery load/delete flow are covered by mocked-client tests
  only; verify them once against a real dataset.
- No vector index is created. Search scans one case's rows, which is fine per case; add an index
  if you ever search across cases.
- Chunking is by OCR paragraph/length. Tables extracted as separate OCR blocks may be split
  across chunks.
- Retrieval is purely semantic (no keyword or SKU-ID matching).
- The intake queries are fixed. Other agents do not use RAG yet.
