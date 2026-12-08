# Data Flow

This page follows a document from upload to a renewal brief, and notes where each guardrail runs. It describes what the code does today. Anything not built yet is under [Not in the flow yet](#not-in-the-flow-yet).

## 1. Ingestion (`POST /ingest?vendor_id=<id>`)

1. The request carries up to three multipart files: `contract`, `invoices` and `usage`. At least one is required, otherwise the API answers `400`.
2. For each file the object store writes `DATA_DIR/<vendor_id>/<label>_<filename>`. The vendor id must be 1 to 64 letters, digits, `_`, `-` or `.` and start with a letter or digit, otherwise the API answers `400`. Path separators in file names are replaced.
   - `.txt` and `.csv` files are encrypted with Fernet (key from `ENCRYPTION_KEY`). The brief and the indexer decrypt them again when they read the file.
   - A `.pdf` is parsed with PyMuPDF straight away and the parsed text and tables are saved next to it.
3. The vendor's `manifest.json` is updated with the stored paths, so later requests find the files by vendor id.
4. One job per file is submitted to the in-process queue (`asyncio.create_task`) and the API answers `202 Accepted` with the job ids.
5. The worker (`workers/parser.py`) reads the file and `storage/indexing.py` splits the text into chunks of 800 characters with an overlap of 80, creates embeddings with sentence-transformers and writes them to `document_chunks` in PostgreSQL (pgvector).
6. Job status is available at `GET /jobs/{job_id}` and `GET /jobs?vendor_id=<id>`: `pending`, `processing`, `completed` or `failed`, with an error message on failure. The statuses are kept in memory and are lost on restart.

## 2. Brief request (`POST /renewal-brief?vendor_id=<id>`)

1. **Cache.** The cache key is the vendor id. Unless the body sets `"refresh": true`, a cached brief younger than one hour is returned immediately. A refreshed brief replaces the cached one.
2. **Inputs.** Paths come from the vendor's manifest. A missing file falls back to the matching file in `examples/`. If there is no contract text the request fails with a message that points to `GET /jobs?vendor_id=<id>` when ingestion jobs are still running.
3. **Injection check.** The contract text is scored against six weighted regular-expression categories (instruction override, credential extraction, external call, data exfiltration, role impersonation, system prompt extraction). A total score above 0.5 stops the request with `400`, records the `injection_detected` metric and stores a trace with `prompt_injection: blocked`. Invoices and usage files are not scanned.
4. **Extraction.** The contract text is split into sentences (heading lines dropped, hard line breaks joined) and a pattern per field picks the sentence that states it: term dates, notice window, auto-renew, price, price increase, liability cap, DPA status, seats. The parsed PDF tables can add values the text does not give. A field the contract does not state stays empty, and each value keeps the sentence it came from. The invoices and usage CSV files are summarised in code (annual spend, allocated and active seats, usage delta of the row for the latest month).
5. **Model synthesis**, only when `LLM_PROVIDER=ollama`:
   1. The estimated cost is checked against `DAILY_BUDGET_USD`. When the budget is spent the call is skipped and `llm_errors_total{reason="budget_exceeded"}` increases.
   2. The prompt in `src/app/agent/prompts/base.md` plus the extracted facts and document text go to Ollama through `ModelRouter` (three attempts with backoff, circuit breaker, `REQUEST_TIMEOUT_S`, `MAX_OUTPUT_TOKENS`). A failed call increases `llm_errors_total{reason="request_failed"}`.
   3. The answer must be JSON that fits the Pydantic schema. If it does not, `validation_failures_total{stage="schema"}` and `llm_errors_total{reason="invalid_schema"}` increase and the model result is dropped.
6. **Citation validation.** This step runs for the model answer and for the extracted facts alike. Each citation carries a `quote`. For the model answer, when a section that claims something has no citation whose quote is found in the cited document, `validation_failures_total{stage="citations"}` increases and one repair call asks the model to quote the evidence exactly. Then every citation is checked: one whose quote is not in its document (or whose document id is unknown) is dropped, and a section left with no verified citation is replaced by an empty section (fail closed, `validation_failures_total{stage="citation_quote"}`). `citation_coverage_ratio` is the share of the five sections that have a citation after that step and `citation_verified_ratio` the share with a verified one.
7. **Fallback.** Without a usable model result the brief is built from the extracted facts. Its citations quote the contract sentences, invoice rows and usage row the values came from (spans `TERM`, `RISK`, `NEGOTIATION`, `PRICING`, `USAGE`); `page` stays empty. The fallback negotiation plan follows fixed rules (a 5 or 10 percent target discount depending on the usage delta), so it is a starting point and not an analysis.
8. **Draft email.** Written by the model when Ollama is enabled and by a template otherwise.
9. **Record.** The brief is cached for one hour, counters and token estimates are recorded, and a `debug_traces` row stores the request id, vendor id, document ids, the steps taken, token estimates and the validation snapshot. OpenTelemetry spans `retrieval`, `llm_call`, `validation` and `response_build` cover the main stages.
10. The response is `{"status": "ok", "request_id": ..., "brief": {...}}`. The request id is the key for `GET /debug/trace/{request_id}`.

## 3. Batch briefs (`POST /renewal-brief/batch`)

The body is a list of vendor ids. Each vendor goes through the same flow with `refresh=false`, and the response reports totals and a result per vendor.

## 4. Evaluation

`eval/harness.py` and `eval/corpus_eval.py` call the runner directly with file paths, so they do not touch the API metrics. See [evals.md](evals.md).

## Not in the flow yet

- Chunk retrieval: the brief reads whole files. The chunks in `document_chunks` are written at ingestion but the brief path does not query them.
- Authentication, PII detection and the tool gateway: the modules exist but no route calls them.
- Object storage in S3 or MinIO: files stay on local disk.
- A scheduled nightly batch: only the batch endpoint runs briefs in bulk.
