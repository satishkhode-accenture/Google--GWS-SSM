# GWS SSM Renewals – Agentic Automation

FastAPI service (Cloud Run) that automates Google Workspace renewal quote configuration using
Google ADK agents, Gemini, and GCP services. See [`main.py`](main.py) for the HTTP routes and
[`src/gws_ssm/agents/`](src/gws_ssm/agents/) for the agents.

This README covers the **analyst review queue** screen and the **RAG pipeline** used by the
Document Intake Agent.

## Human checkpoints and the analyst review queue

Everything the orchestrator needs a person for is a **typed checkpoint**
([`models/checkpoint.py`](src/gws_ssm/models/checkpoint.py)) stored on the case: a type, a title,
a `payload` with the data a screen needs, and, once answered, the analyst's `decision`.

| Type | Raised when | Screen |
|---|---|---|
| `field_review` | A document has doubtful extracted fields (key = document) | Built: editable fields table |
| `entity_choice` | The Entity Resolver can't pick one legal entity / contact | Built: candidate picker + manual entry |
| `quote_review` | The quote has been built and validated | Built: quote, issues, editable approval reason, approve / send back |
| `skyvine_pricing` | The quote stage has no approved SKU pricing yet (also after a quote is sent back) | Built: pricing table with suggestions |
| `baseline_conflicts` | The reconciliation agent found disagreements between Google Admin, Oreo and Cloud Orders Reporting | Built: conflicts with one-click choices + editable baseline |
| `pricing_confirm` | The case reached PRICING and pricing hasn't been confirmed with the sales specialist | Built: year-by-year quantities and discounts + who confirmed it and how |
| `agreement_review` | The agreement stage needs the parties, has drafted an agreement, or ended in custom terms / a reseller deal | Built: parties form, draft review, acknowledgements |
| `close_out` | Booking and provisioning are confirmed | Built: the update to sales, then closing the Vector case |
| `task` | Anything without its own screen (e.g. legacy string tasks) | Shown as a task with its details and a "Mark done" button |

Resolving a checkpoint records the decision, adds an audit entry, and **re-runs the case**, so the
orchestrator picks up where it waited. Adding the same checkpoint again while one is open does
nothing, so repeated orchestrator runs don't pile up duplicates.
`RenewalState.analyst_pending_items` is now derived from the open checkpoints (the Cloud Workflow
still reads it); older Firestore documents that only have that list of strings load as `task`
checkpoints.

### Review screen

Open `/review` on the running service (e.g. `http://localhost:8080/review`). Deep-link to a case
with `/review#case=<case_id>`.

The screen lists every non-terminal case with open checkpoints or doubtful extracted fields,
longest-waiting first, with search and an "only doubtful fields" filter.

**Doubtful fields** — an editable table per document:

- **Unchanged value** → confirmed as extracted.
- **Edited value** → saved as a correction (numbers stay numbers; objects/lists are edited as JSON).
- **Field not found in the document** → enter a value; if left empty it stays in the queue.

When a document has no doubtful fields left, its checkpoint resolves and, if no document anywhere
on the case still has doubtful fields, the case is re-run.

**Entity choice** — the agent's candidates (legal entity, contact, billing account, PPID, last
close date) as radio options, plus "Enter manually". A candidate without a legal entity ID or
contact ID can't be picked. The choice is saved to `case.metadata["entity_resolution"]`, which the
orchestrator uses to create the Vector opportunity and the quote builder reads later; the agent is
not asked again.

The candidates come from the domain's past **stage-4 (closed) deals**, fetched with
`VectorConnector.list_closed_deals` (not `list_renewal_opportunities`, which looks forward at stages
0-2 and is the scanner's query). Only deals closed within the last 730 days count, newest first, and
at most 20 go to the model. The resolver only auto-resolves when the model names a legal entity and
contact that appear in one of those deals; otherwise (an invented ID, an unreadable answer, or no
past deals at all, in which case the model is not asked) the analyst is asked and is offered one
candidate per distinct entity and contact from the real deals.

**Close-out** — raised once the booking monitor confirms provisioning. It shows the case's
IDs (opportunity, quote, agreement, booking order, Skyvine request), the term and total, and two
steps:

1. *The update to the sales specialist.* The drafted message is editable. Choose **Post to the Chat
   space** (the service sends it to the case's space; outside shadow mode only, and not offered if
   the case has no space), **I've posted it myself**, or **No update needed** (a note is required).
   A message containing `[MISSING]` can't be posted.
2. *Closing the case in Vector.* There is no API for it, so the screen links to the Vector case and
   the analyst ticks a box once they've closed it there.

Finishing marks the case DONE / CLOSED. Posting to Chat happens before anything is saved, so a
failure returns 502, changes nothing and can be retried. The case now stays in the CLOSE stage
(and in the review queue) while it waits: it used to be marked DONE the moment the task was raised,
which hid it from the queue, and the booking order ID is now saved on the case.

**Agreement** — one checkpoint type, four situations (told apart by the checkpoint's `key`):

- `parties_needed`: the agreement is created in Vector from `bill_to`, `ship_to` and `signer_id`
  in case metadata, which nothing used to fill in, so the stage now asks first and drafts nothing
  until it has them. The form starts from the legal entity chosen earlier (or from the parties
  entered before a re-draft); bill-to needs a legal entity ID and billing account ID, ship-to a
  legal entity ID (with a "same as bill-to" option), and a signer contact ID. A "customer needs
  custom contract language" box routes the case to DPO/DSS instead of drafting.
- `drafted`: shows the draft (agreement ID, contract type, term, clause options, parties, and the
  cover note for the sales specialist, which is now kept) with two outcomes. **Confirm** records who it
  was confirmed with and how. **Re-draft** (note required) clears the parties, remembers them as the
  starting point for the next attempt, and sends the case back to the agreement stage. It is refused
  once the case is booked or provisioned. A draft already created in Vector is not deleted.
- `custom_terms` / `partner_notified`: a short acknowledgement with an optional note (ticket or chat
  link).

In shadow mode the agreement stage now runs without a Vector quote ID (the drafter's shadow path
doesn't call Vector); outside shadow mode a missing quote ID still stops it.

A shadow case now runs all the way to the end. With nothing submitted there is no approval or
provisioning to poll, so the approval stage advances at once (audit `approval_simulated`) and the
close stage raises the close-out task straight away, marked `simulated` (audit `close_out_simulated`;
the screen shows provisioning as "not applicable"). The analyst finishes it as usual; nothing is
posted to Chat. Shadow runs therefore do not exercise the booking monitor or approval tracker.

**Pricing confirmation** — a record that the year-by-year pricing was agreed with the sales
specialist. The screen shows the specialist (from the Vector case), the term, plan, partner margin and
current contract, then a table of SKUs with a quantity and one discount per contract year. Starting
rows come from the SKUs the intake agent read from documents, with the prior contract's discount in
year 1; later years are left blank because they have to come from sales. The analyst also records who
confirmed (a valid email), how (chat / email / call / meeting / other), optional notes, and ticks a
box saying they checked. If baseline conflicts are still open it says so: the case won't move on
until both are done.

The confirmation is saved to `case.metadata["confirmed_pricing"]` and kept in the checkpoint
decision for the audit trail. It becomes the first choice of starting rows on the Skyvine pricing
screen (after a previous Skyvine entry), but it does **not** by itself change what is sent to Vector
or Skyvine.

**Baseline conflicts** — the reconciled baseline (subscription, plan, channel, contract dates,
billing, partner margin, prior discounts by SKU) next to the conflicts found while building it.
The reconciliation agent writes conflicts as prose; when a line looks like
`contract_end: Admin says 2024-12-31, Oreo says 2025-01-15` each source's value becomes a
"Use ... (Source)" button that fills the field, and the disputed fields are highlighted. Other
wording is shown as-is for the analyst to resolve by editing. A live readout shows the contract term
the dates produce, since it sets the number of pricing years and the quote term.

"Confirm baseline" validates and stores the values on the case (`prior_contract` and
`case.prior_contract`), clears `source_conflicts`, and keeps the disputed text and the chosen values
in the checkpoint decision for the audit trail. Only the editable fields above can change (not the
domain or sources); dates must be valid with the end after the start, partner margin and discounts
0–100, channel one of direct / reseller / distributor. The orchestrator won't move a case from
PRICING to the opportunity stage while this checkpoint is open, even if pricing was confirmed.

**Contract term.** One rule, `PriorContractData.term_months`, is used by the review screens, the
quote builder, the Skyvine filler and the Vector opportunity: the end date is the term's last day, so
2024-01-01 → 2026-12-31 is 36 months, with a minimum of 12 and 12 when dates are unknown.

**Skyvine pricing** — a table of the approved SKUs: ID, name, quantity, list price (per seat per
month) and discount, with live net price and first-year value per row. For a multi-year term there
is one discount input per contract year, because the quote validator requires one ramp per year.
Starting rows come from the previous entry for the case (e.g. after a quote was sent back, with the
reviewer's note shown), then from the SKUs the intake agent read from documents, with the prior
contract's discount as a first guess; every number must be confirmed. Discounts over 80% show a
warning. An optional Skyvine approval reference is stored in `case.metadata["skyvine_approval_ref"]`.

Saving writes `case.metadata["approved_skus"]` (with `year_discounts` as `[{"discount": x}, ...]`
for multi-year terms, the first year's discount also stored as the line discount) and
`case.metadata["list_prices"]` (SKU → list price), which are what the quote builder, validator and
Skyvine filler read, then re-runs the case so the quote is built. Validation is enforced on the
server (whole numbers for quantity, list price above 0, discounts 0–100, no duplicate SKUs, the
right number of yearly discounts) and rejects the whole submission if any row is bad.

**Quote review** — the built quote (entity, term, billing, partner margin), every line with its
list/discount/net price and yearly ramps (a missing entitlement is flagged), the validation issues
with the next step the SOP prescribes for each (CPQ bug, fast-track exception + DSS chat, deal room
note), and the drafted approval reason as editable text.

- **Approve** needs a non-empty approval reason with no `[MISSING]` placeholders left, and, if there
  are validation issues, an explicit acknowledgement. The case moves to the APPROVAL stage and the
  Vector quote ID is recorded on the case.
- Outside **shadow mode** approving also submits the quote to Vector (`POST /quotes/{id}/submit`)
  with the approval reason. This happens *before* anything is saved: if Vector fails the API
  returns 502, the case is unchanged and the analyst can retry. In shadow mode nothing is sent.
- **Send back for new pricing** (note required) discards the quote and the approved pricing, so the
  case asks for new Skyvine-approved pricing on its next run. A quote already created in Vector is
  not deleted; it stays there as an orphan draft.
- While a quote review is open, re-running the case does not rebuild the quote, so it won't
  refill the Skyvine request or create a second quote in Vector.

| Route | Purpose |
|---|---|
| `GET /review` | The screen ([`static/review.html`](src/gws_ssm/static/review.html), no build step, no external assets) |
| `GET /review/queue` | Cases waiting on an analyst, oldest first, with their open checkpoints |
| `POST /cases/{id}/documents/review` | Body: `doc_id`, `corrections` (`field → value`), `confirmed` (field list), `analyst_email` |
| `POST /cases/{id}/checkpoints/{checkpoint_id}/resolve` | Body: `decision`, `analyst_email`. Entity choice: `{"candidate_index": n}` or `{"manual": {...}}`. Close-out: `{"post_method": "chat" | "manual" | "none", "message": "...", "vector_case_closed": true, "notes": "..."}`. Agreement: `{"bill_to": {...}, "ship_to": {...}, "signer_id": "...", "custom_terms": false}` (parties), `{"action": "confirm", "confirmed": true, "confirmed_with": "...", "method": "..."}` or `{"action": "redraft", "note": "..."}` (draft), `{"acknowledged": true}` (other outcomes). Pricing confirmation: `{"confirmed": true, "confirmed_with": "sales@x.com", "method": "chat", "skus": [{"sku_id", "sku_name", "quantity", "discounts": [one % per year]}], "notes"}`. Baseline conflicts: `{"baseline": {"contract_end": "2026-12-31", "partner_margin": 12, "discounts": {...}, ...}}`. Skyvine pricing: `{"skus": [{"sku_id", "sku_name", "quantity", "list_price", "discount" or "year_discounts"}], "approval_ref"}`. Quote review: `{"action": "approve", "approval_reason": "...", "acknowledged_issues": true}` or `{"action": "send_back", "note": "..."}`. 404 unknown, 409 already resolved, 422 invalid, 502 Vector submission / Chat post failed |
| `POST /cases/{id}/advance` | Unchanged: bulk-resolves **all** open checkpoints and re-runs (for Cloud Workflows / old clients) |

Code: [`review.py`](src/gws_ssm/review.py). Notes:

- The analyst email is typed into the screen and recorded in the audit trail; it is **not
  verified**. Put the service behind Cloud Run IAM / IAP if the queue must be access-controlled.
- Extracted and agent-generated text is untrusted; the page renders it only as text.
- Saving loads and rewrites the whole case document, as `advance` does, so a save that overlaps
  an orchestrator run on the same case can overwrite the other's changes.
- The queue endpoint reads all non-terminal cases and filters in memory; fine for hundreds of
  cases, revisit if volume grows.

## Calling Gemini

Every agent and service that asks Gemini something does it through
[`llm.py`](src/gws_ssm/llm.py):

- `run_agent(agent, prompt)` runs an ADK `LlmAgent` in a fresh session and returns the final answer
  text. ADK's `Runner.run_async` is a keyword-only async generator that needs a session and a
  `Content` message; calling it as `await runner.run_async(prompt)` (as the code originally did)
  raises a `TypeError`, so it must not be called directly.
- `parse_json_object(text)` reads the JSON object an agent was asked for, tolerating a ` ```json `
  fence or a sentence around it, and raises `LlmOutputError` otherwise. The error never repeats the
  model's text, which may contain customer data.
- It points the Gemini client at Vertex AI from the service's own settings (`GCP_PROJECT_ID`,
  `VERTEX_AI_LOCATION`) with `setdefault`, so a deployment can override the environment variables.

What happens when an answer can't be read: the **entity resolver** falls back to asking the analyst
(it never auto-picks), the **reconciliation agent** raises (the case goes to ERROR and is visible)
rather than building an empty baseline, and **document intake** fails the upload with a 502 that
saves nothing, so it can be retried.

**Do not put `{name}` placeholders in an agent's instruction.** ADK fills `{name}` from session
state and raises `KeyError` if it is missing; text such as a JSON example with spaces or quotes is
fine. `tests/test_llm.py` checks every instruction in the code base against this, and runs each
through the real ADK when it is installed.

`google-adk` is pinned to `>=2.15.1,<3`, the version this API was verified against.

## Google Workspace

[`connectors/workspace.py`](src/gws_ssm/connectors/workspace.py) authenticates with the service
account key in Secret Manager (`gws-ssm-workspace-sa`) and fetches a fresh token when the last one
has expired. Chat messages are posted as the app. Gmail and Drive act for a user, which needs
domain-wide delegation: set `WORKSPACE_DELEGATED_USER`; without it those calls refuse to run.
Nothing in the current flow sends email or uploads to Drive; only Chat posting is used.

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

With `google-adk` installed, [`tests/test_llm.py`](tests/test_llm.py) also runs agents through the
**real** ADK with only the model faked (13 extra tests, skipped otherwise). Run the suite both with
and without it before relying on a change to how agents are called.

## Who is the analyst

The email on every decision and audit entry used to be whatever the page sent. With `AUTH_MODE` set it
comes from a token Google signed, checked in `gws_ssm/identity.py`; the email in the request body is
ignored and the review page shows it read-only.

| `AUTH_MODE` | Source | Needs |
|---|---|---|
| `off` (default) | the email typed on the page, unverified | nothing; **local use only** (a warning is logged) |
| `iap` | `X-Goog-IAP-JWT-Assertion` (service behind Identity-Aware Proxy) | `AUTH_AUDIENCE=/projects/N/global/backendServices/ID` |
| `google` | `Authorization: Bearer <Google ID token>` (Cloud Run IAM) | `AUTH_AUDIENCE=<service URL>` |

`ANALYST_ALLOWED_DOMAINS` / `ANALYST_ALLOWED_EMAILS` limit who may use the review screens (empty = any
signed-in user). No token, a bad one or an unverified email is 401; a signed-in user not on the list
is 403. The machine endpoints (`/advance`, `/cases/scan`, `/cases/{id}/run`, `/document`,
`GET /cases/{id}`) need a valid sign-in but not the list, so Cloud Scheduler and Workflows must send an
OIDC token for `AUTH_AUDIENCE`; `/health` stays open. With `SHADOW_MODE=false` the service refuses to
start while `AUTH_MODE=off`. Verification is tested with a fake verifier; real IAP/IAM tokens have not
been checked.

## Replaced quotes and agreements

Sending a quote back for new pricing, or re-drafting an agreement, replaces something already created in
Vector. The connector has no cancel call, so the old one is tracked instead of forgotten: the analyst
gets a "Withdraw the superseded quote/agreement ... in Vector" task under Pending tasks, and the
close-out screen refuses to finish the case until those tasks are marked done. Sending a quote back also
clears the case's quote ID, and a quote rebuilt afterwards is always a new one, even for identical
pricing. Shadow mode creates nothing, so it flags nothing. Withdrawing is still manual: add
`cancel_quote` / `void_agreement` calls once Vector's API for them is known.

## Retries and timestamps

Connector calls used to retry any error three times, including 404s and POSTs whose response was lost,
which could create a second quote or opportunity. `connectors/retry.py` now retries reads on network
errors, timeouts, 429 and 5xx, and retries creates/submits (opportunity, quote, submit, agreement,
Skyvine request) only when the request provably never arrived (could not connect) or got 429. After three
attempts the original error is raised. Timestamps come from `gws_ssm.clock.utcnow()` (naive UTC, as
before) instead of the deprecated `datetime.utcnow()`; the test run has no warnings.

## Demo

`python demo/run_demo.py` serves the real review screens and the real orchestrator on sample data, with
Vector, Skyvine, Gemini, Firestore and Chat replaced by fakes (nothing leaves the machine). Open
`http://localhost:8765/review`. `demo/WALKTHROUGH.md` is the script for a live presentation;
`python demo/selftest.py` checks every step of it (also run by the test suite).

`RenewalOrchestrator.run_to_wait` keeps advancing a case until a stage makes no progress (it is waiting on
an analyst or an outside system). Analyst decisions, new cases and `/advance` use it; `/cases/{id}/run`
still advances exactly one stage.

## Concurrent edits

Each case document carries a `version`. `StateStore.save` runs in a Firestore transaction and refuses
(`CaseConflictError`) a save whose version is not the stored one, then bumps it. So an analyst decision
and an orchestrator run can no longer overwrite each other:

- The review endpoints answer **409** ("changed while you were working — reload"); nothing is written.
- `RenewalOrchestrator.run` reloads and starts again (up to 3 attempts) instead of recording an error.
- The scanner skips a case someone else opened first.
- `POST /cases/{id}/document` and `/advance` redo their change on a fresh copy (3 attempts, the slow
  document reading is not repeated) and answer 409 if the case keeps changing. Any other stale save that
  reaches the API also answers 409 rather than 500.

**No repeated side effects.** Calls to Vector and Chat (quote submit, close-out post, opportunity,
quote and agreement creation, Skyvine fill, Chat milestones) go through `effects.once`. When one
succeeds its result is written at once to the case's `effects` ledger (a field-path update that
ignores the version, and that every save merges back in), so a retry after a refused save reuses it.
Keys carry what makes a call different (checkpoint id, SKU digest, number of agreement reviews), so a
genuinely new request after a send-back is still made. If a call succeeds but the ledger write fails,
the endpoint says so (502) rather than claiming nothing happened.

Still open: a crash between a call succeeding and the ledger write repeats it, and Chat milestone
messages are once per milestone per case. The logic is tested against a fake store; the Firestore
transaction and field-path update have not run against real Firestore.

## Known limitations

- The `VECTOR_SEARCH` SQL and the BigQuery load/delete flow are covered by mocked-client tests
  only; verify them once against a real dataset.
- No vector index is created. Search scans one case's rows, which is fine per case; add an index
  if you ever search across cases.
- Chunking is by OCR paragraph/length. Tables extracted as separate OCR blocks may be split
  across chunks.
- Retrieval is purely semantic (no keyword or SKU-ID matching).
- The intake queries are fixed. Other agents do not use RAG yet.
