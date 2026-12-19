# Renewal Desk Agent

[![CI](https://github.com/ahmedbadawy4/llm-renewal-desk-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/ahmedbadawy4/llm-renewal-desk-agent/actions/workflows/ci.yml)

A prototype LLM agent for SaaS vendor renewals. It reads a vendor contract (PDF), invoices (CSV) and a usage export (CSV) and returns a structured renewal brief: renewal terms, pricing, usage, risk flags, a negotiation plan and a draft email. Every section carries citations, and a section without a citation is blanked instead of being passed on.

The repository is a reference build. It shows how to put guardrails, observability, packaging and delivery around an LLM call. It is not a finished product, and the [Design limits](#design-limits) section lists what is simplified.

## What it does

1. **Ingest.** `POST /ingest` stores the files per vendor, encrypts the text and CSV files at rest and queues a background job per file. The job parses the PDF with PyMuPDF, then chunks and embeds the text into pgvector.
2. **Extract.** The contract is split into sentences and a pattern per field picks the sentence that states it: term dates, notice window, auto-renewal, price, price increase, licensed seats, liability cap, DPA status. A field the contract does not state stays empty, and each value keeps the sentence it came from. Invoices and usage are summarised with plain Python.
3. **Check the input.** A weighted, pattern-based classifier scans the contract text for prompt injection. A hit stops the request before any model call and answers with an error.
4. **Synthesise.** Ollama receives the extracted facts and the evidence and must answer in JSON that matches the `RenewalBriefSynthesis` schema. A daily budget check runs first.
5. **Validate.** Pydantic enforces the schema (`extra="forbid"`). Every citation carries a `quote`, and the quote must be found in the cited document. A citation whose quote is not there is dropped, and a section left with no verified citation is blanked (fail closed). Citation coverage and the share of verified sections are recorded.
6. **Fall back.** If the model is unreachable, over budget or returns invalid JSON, the brief is built from the extracted facts alone.

## What is in the repository

| Area | What exists |
| --- | --- |
| API | FastAPI app with ingestion, brief generation, batch, job status, health, metrics and debug trace endpoints |
| Agent | Runner, Pydantic schemas, citation validators, injection classifier, prompt template |
| Agent tools (MCP) | `mcp-server/`: an MCP server with three read-only tools over the API, bearer-token authentication, Prometheus metrics, OpenTelemetry traces and its own image |
| LLM access | Ollama client and a model router with retry and backoff (3 attempts) and a circuit breaker per provider (opens after 5 failures, retries after 60 s) |
| Retrieval | PDF parsing, chunking, sentence-transformers embeddings, pgvector store, hybrid search (vector similarity plus PostgreSQL full-text rank) |
| Storage | Local filesystem object store with a per-vendor manifest, PostgreSQL for vectors, jobs and debug traces, five Alembic migrations |
| Observability | Prometheus metrics, OpenTelemetry traces through a collector, two Grafana dashboards, Prometheus alert rules |
| Packaging | Dockerfile, Docker Compose stack, Helm chart for a local Kubernetes cluster, Helm values for Amazon EKS |
| Delivery | GitHub Actions for lint, types, tests, eval smoke, chart and Terraform checks and image build; a kind cluster job that installs the chart and checks the MCP server with an MCP client; manual deploy workflows for ECS and EKS |
| Infrastructure as code | Terraform for AWS: VPC, ALB, ECS Fargate, RDS PostgreSQL and S3 |
| Evaluation | A synthetic corpus of 45 contracts scored for field accuracy and citation support, with a held-out split and a CI gate on the scores, plus a harness for behaviour cases (injection, missing files, budgets) |
| UI | A static page in `ui/` and Next.js sources in `ui-react/` |

## Quick start

### Docker Compose

```bash
make docker-up          # app, PostgreSQL, MinIO, Prometheus, Grafana, OTel collector
make ingest-sample      # load the bundled example files for vendor_123
```

The default provider is Ollama on the host (`http://host.docker.internal:11434`):

```bash
ollama serve
ollama pull llama3.1:8b
```

Ask for a brief:

```bash
curl -sS -X POST "http://localhost:8000/renewal-brief?vendor_id=vendor_123" \
  -H "Content-Type: application/json" \
  -d '{"refresh": false}' | python -m json.tool
```

Grafana runs on http://localhost:3000 and Prometheus on http://localhost:9090.

### Helm on a local Kubernetes cluster

```bash
make helm-install            # builds the image, installs the chart with Ollama inside the cluster
make helm-ingest-sample
make helm-renewal-brief
```

`make helm-install-ollama-external` uses an Ollama that runs on the host instead. Grafana is on http://localhost:30030 and the UI on http://localhost:30081. If the cluster does not expose NodePorts, run `make helm-port-forward`.

For kind, load the image into the cluster by name: `make helm-install KIND_CLUSTER=<name>`. To pin the Helm and kubectl commands to one context, add `KUBE_CONTEXT=<context>`.

## Architecture

```text
 client / UI
     |
     v
 FastAPI ──> rate limit, metrics middleware
     |
     |  POST /ingest ──> object store (local files, encrypted) ──> job queue ──> parse, chunk, embed ──> pgvector
     |
     |  POST /renewal-brief
     v
 agent runner
     1. read stored contract, invoices, usage
     2. injection classifier ──(hit)──> error, no model call
     3. sentence-level extraction and CSV summaries
     4. daily budget check
     5. model router ──> Ollama (retry, circuit breaker)
     6. schema and citation quote check, fail closed
     7. fallback to the extracted facts when step 5 fails
     8. cache, metrics, debug trace (PostgreSQL)
```

More detail is in [docs/architecture.md](docs/architecture.md) and [docs/data-flow.md](docs/data-flow.md).

## API

| Method and path | Purpose |
| --- | --- |
| `POST /ingest?vendor_id=` | Upload `contract`, `invoices` and `usage` as form files. Returns `202` with the job ids and the stored file paths. The vendor id is 1 to 64 letters, digits, `_`, `-` or `.`, starting with a letter or digit, and anything else gets `400` |
| `GET /jobs`, `GET /jobs/{job_id}` | Status of the background processing jobs |
| `POST /renewal-brief?vendor_id=` | Generate a brief |
| `POST /renewal-brief/batch` | Generate briefs for a JSON array of vendor ids |
| `GET /demo/renewal-brief` | Generate a brief from the bundled example files |
| `GET /search?vendor_id=&query=&top_k=` | Keyword search (BM25) over the vendor's contract text. Returns passages with their clause heading, best first |
| `GET /health` | Liveness |
| `GET /llm/health` | Reachability of the configured LLM endpoint |
| `GET /metrics` | Prometheus metrics |
| `GET /debug/trace/{request_id}` | Stored trace of one request |
| `GET /debug/traces`, `GET /debug/traces/export` | Search and export stored traces |

The body of `POST /renewal-brief` accepts `refresh` (skip the cache) and optional `llm_provider` (`mock` or `ollama`), `ollama_base_url` and `ollama_model` for a single request.

An abridged response (each section has more citations than shown; `LLM_PROVIDER=mock`, the bundled example files):

```json
{
  "status": "ok",
  "request_id": "0b4f0c0b-acde-4c11-9bdb-2f0f4e9497db",
  "brief": {
    "vendor_id": "vendor_123",
    "renewal_terms": {
      "term_start": "2024-01-01",
      "term_end": "2024-12-31",
      "notice_window_days": 90,
      "auto_renew": true,
      "citations": [{
        "doc_id": "examples/sample_contract.pdf", "span": "TERM",
        "quote": "This Agreement will auto-renew for successive one-year terms unless either party provides written notice of non-renewal at least 90 days prior to the expiration date."
      }]
    },
    "pricing": {
      "annual_spend_usd": 120000.0,
      "uplift_clause_pct": 5.0,
      "citations": [
        {"doc_id": "examples/invoices.csv", "span": "PRICING", "quote": "INV-2024-001,vendor_123,2024-01-01,2024-03-31,30000,500"},
        {"doc_id": "examples/sample_contract.pdf", "span": "PRICING", "quote": "Upon renewal, pricing may increase by up to 5% annually."}
      ]
    },
    "usage": {
      "allocated_seats": 500, "active_seats": 475, "delta_percent": -5.0,
      "citations": [{"doc_id": "examples/usage.csv", "span": "USAGE", "quote": "2024-10,vendor_123,500,475,\"Some teams churned, usage decreased\""}]
    },
    "risk_flags": {
      "auto_renew_soon": false, "liability_cap_multiple": 2.0, "dpa_status": "present", "pii_risk": null,
      "citations": [{"doc_id": "examples/sample_contract.pdf", "span": "RISK", "quote": "Vendor's total liability under this Agreement shall not exceed 2x the annual license fee paid by Customer."}]
    },
    "negotiation_plan": {
      "target_discount_pct": 5.0, "walkaway_delta_pct": 10.0,
      "levers": ["Usage below contracted seats", "Seek uplift waiver", "Consider multi-year stabilization"],
      "citations": [{"doc_id": "examples/usage.csv", "span": "NEGOTIATION", "quote": "2024-10,vendor_123,500,475,\"Some teams churned, usage decreased\""}]
    },
    "draft_email": {"subject": "vendor_123 renewal discussion", "body": "Hi Vendor_123 team, ..."}
  }
}
```

## MCP server

`mcp-server/` is an [MCP](https://modelcontextprotocol.io) server over Streamable HTTP for agents and MCP hosts. It exposes `get_renewal_brief`, `search_contract` and `list_ingestion_jobs`, all read-only, behind a bearer token, and calls the API over HTTP. It reports Prometheus metrics and passes the trace context to the API, so one trace covers the tool call and the work behind it. Details, configuration and limits are in [mcp-server/README.md](mcp-server/README.md).

```bash
helm upgrade --install renewal-desk charts/renewal-desk --namespace renewal-desk --create-namespace \
  --set mcp.enabled=true --set-string mcp.authToken="$(openssl rand -hex 24)" \
  --set mcp.image.repository=renewal-desk-mcp --set mcp.image.tag=local
```

## Guardrails

- **Injection check before the model.** Weighted regular-expression categories, score threshold 0.5. A hit raises an error and records an `injection_detected` metric and trace.
- **Constrained output.** One system prompt, a JSON-only answer and a strict Pydantic schema.
- **Citations or nothing.** A citation must quote text that is in the cited document. A section that claims something and has no verified citation is blanked. The quote check proves the text exists, not that it supports the value; the eval scores that separately.
- **Budget and limits.** A daily spend estimate (`DAILY_BUDGET_USD`), an output token cap and a request timeout. Requests are limited to 100 per 60 seconds per client address and path (`RATE_LIMIT_MAX_REQUESTS`, `RATE_LIMIT_WINDOW_SECONDS`).
- **Path checks.** Vendor ids and uploaded file names cannot leave the vendor's folder under `DATA_DIR`.
- **Encryption at rest.** Uploaded `.txt` and `.csv` files are encrypted with a Fernet key taken from `ENCRYPTION_KEY` and decrypted when the brief and the indexer read them. PDFs and the data derived from them are not encrypted. Without the variable a fixed demo key from the source is used, which protects nothing.
- **Deterministic fallback.** The brief is still produced from the extracted facts when the model fails.

## Observability

Main metrics at `/metrics`:

| Metric | Type |
| --- | --- |
| `api_requests_total` (`path`, `method`, `status`) | counter |
| `api_request_latency_seconds` (`path`, `method`) | histogram |
| `agent_requests_total` (`status`) | counter |
| `agent_tokens_total`, `llm_tokens_total` (`direction`) | counter |
| `llm_errors_total` (`reason`) | counter |
| `validation_failures_total` (`stage`) | counter |
| `citation_coverage_ratio` | gauge |
| `citation_verified_ratio` | gauge |
| `llm_request_latency_seconds` (`provider`) | histogram |
| `renewal_briefs_generated_total` (`vendor_id`) | counter |

Traces go to the OpenTelemetry collector over OTLP. Each brief also stores a debug trace in the `debug_traces` table with the document ids, token counts, validation result and citation coverage.

The Compose stack loads [infra/prometheus/alerts.yml](infra/prometheus/alerts.yml): high latency, high error rate, low citation coverage, LLM provider failures and an exceeded budget. Grafana loads the dashboards in `infra/grafana/dashboards`.

![Grafana Renewal Desk dashboard](docs/assets/grafana-chart.png)

## Evaluation

`make corpus-eval` runs the brief generator on 45 synthetic contracts, each with invoices, a usage file and the values the brief should contain. A field is correct, wrong, or left empty. A field counts as cited when a citation quotes the sentence or row that states the value. With `LLM_PROVIDER=mock` no model is called, so the run is repeatable and CI fails when a score falls below [eval/corpus/baseline.json](eval/corpus/baseline.json).

| Measure | dev (33 cases) | held-out (12 cases) |
| --- | --- | --- |
| Field accuracy | 100.0% | 78.8% |
| Wrong value | 0.0% | 0.0% |
| Left empty although the contract states it | 0.0% | 21.2% |
| Fields with a citation quoting the right text | 100.0% | 80.3% |

How to read it: the extraction code was fixed against the dev cases, which started at 80.4% and reached 100%, so the dev score only shows that those failure classes are covered. The held-out cases were written afterwards with other wording and are not used to tune the code, so their score is the one to read. The misses are all empty fields: where the extraction does not recognise a sentence it says nothing and does not guess. The contracts are synthetic, written for this repository, and real contracts are harder. Scores with a model are not recorded yet. Details, the full scorecard and the limits are in [docs/evals.md](docs/evals.md).

## UI

`ui/` is a static page that talks to the API. Start the API with `make run-api`, then:

```bash
python -m http.server 5173 -d ui
```

Open http://localhost:5173. It uploads files, requests a brief and shows the debug trace. `ui-react/` holds Next.js sources for a second version of the UI; see its `package.json` for the scripts.

![Renewal Desk UI sample](docs/assets/ui-sample.png)

## Development

```bash
make install        # poetry install
make run-api        # uvicorn with reload
make lint           # ruff
make type           # mypy
make test           # pytest
make eval           # eval harness with the behaviour cases
make smoke-eval     # loads the eval cases and writes the report, does not run the agent
make corpus-eval    # scores the synthetic corpus and fails below the baseline (no model call)
make helm-lint      # lint and render the Helm chart
```

Configuration comes from environment variables (a `.env` file is read too):

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLM_PROVIDER` | `ollama` | `ollama` calls the model. Any other value, such as `mock`, skips the model and uses the extracted facts |
| `LLM_BASE_URL` | `http://host.docker.internal:11434` | Ollama endpoint |
| `LLM_MODEL` | `llama3.1:8b` | Ollama model |
| `MAX_OUTPUT_TOKENS` | `800` | Output token cap |
| `REQUEST_TIMEOUT_S` | `30` | Timeout of one model call |
| `DAILY_BUDGET_USD` | `1.0` | Daily spend estimate limit, `0` turns it off |
| `DATABASE_URL` | `postgresql://postgres:postgres@localhost:5432/renewaldesk` | PostgreSQL connection string |
| `DATA_DIR` | `.data` | Where uploaded files are stored |
| `ENCRYPTION_KEY` | unset (demo key) | Fernet key for uploaded `.txt` and `.csv` files. Create one with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `RATE_LIMIT_MAX_REQUESTS` | `100` | Requests allowed per window and client address and path |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Length of the rate-limit window |
| `CORS_ORIGINS` | local UI ports | Allowed origins |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL` | unset | Registers the OpenAI client in the router (see Design limits) |

## Deployment

**Docker Compose** (`infra/docker-compose.yml`) runs the app with PostgreSQL, MinIO, Prometheus, Grafana and the OpenTelemetry collector. The credentials in it are local demo values.

**Helm** (`charts/renewal-desk`) installs the app, UI, PostgreSQL, Prometheus, Grafana, the OpenTelemetry collector, MinIO and optionally Ollama. It is a demo stack for a local cluster: it uses NodePort services and demo database credentials, so do not install it on a shared cluster as it is. Ingress is optional:

```bash
helm upgrade --install renewal-desk charts/renewal-desk \
  --namespace renewal-desk --create-namespace \
  --set ingress.enabled=true \
  --set ingress.className=nginx
```

**AWS** (`infra/terraform`) defines a VPC, an Application Load Balancer, an ECS Fargate service, RDS PostgreSQL and an S3 bucket. [infra/terraform/README.md](infra/terraform/README.md) has the variables and the backend setup. `.github/workflows/deploy.yml` is a manual workflow that builds the image, pushes it to ECR and updates the ECS service.

**Amazon EKS** (`charts/renewal-desk/values-eks.yaml`, `.github/workflows/deploy-eks.yml`) installs the same chart on an existing EKS cluster with the MCP server published on an internal ALB. It is a reference setup: the cluster, the ECR repositories and the IAM role are yours to create, and [docs/eks.md](docs/eks.md) lists what they need.

## Pipeline

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on pushes to `main` and on pull requests:

| Job | Steps |
| --- | --- |
| `build-and-test` | Ruff, mypy, pytest, eval smoke, corpus eval against the baseline, Gitleaks, Docker build |
| `helm` | `helm lint` and `helm template` of the chart (defaults, ingress, MCP, EKS values), and kubeconform against the Kubernetes 1.31 schemas |
| `mcp-server` | Ruff, mypy and pytest for the MCP server, and its Docker build |
| `kind` | Builds both images, installs the chart on a kind cluster (API, PostgreSQL, collector, Prometheus, two MCP replicas) and runs `mcp-server/e2e/check_deployment.py` against it |
| `terraform` | `terraform fmt -check` and `terraform validate` without a backend |

## Troubleshooting

- **Grafana is empty.** Generate traffic: `make helm-traffic REQUESTS=10 SLEEP=1`.
- **NodePorts are not reachable.** Use `make helm-port-forward`.
- **Reset the Compose state.** `docker compose -f infra/docker-compose.yml down -v` and remove `.data`.
- **Migration pod fails.** Check the PostgreSQL connection and that the pgvector extension can be created.

## Design limits

- **Retrieval is not on the brief path.** Documents are chunked, embedded and stored in pgvector at ingestion, and `rag/retrieval.py` implements the hybrid search, but the runner reads the extracted text directly. Hooking the search into the runner is the next step for long contracts.
- **Hybrid search ranks with PostgreSQL full-text rank, not BM25.** The vector score has weight 0.7 and a simple rerank follows. When the vector store is off, a placeholder result is returned.
- **One model in practice.** The router has an OpenAI client and selection rules, but the runner always asks for standard quality and only calls the router when `LLM_PROVIDER=ollama`, so Ollama serves every request. The per-request override accepts `mock` or `ollama`.
- **Extraction is pattern based.** On the held-out synthetic contracts it states the right value for 79% of the fields, never a wrong one, and leaves the rest empty (see [Evaluation](#evaluation)). Real contracts are harder than the synthetic ones. Wording the patterns do not know needs a new pattern or the model.
- **State is per process.** The daily budget tracker, the response cache (one hour) and the rate limiter live in memory, so they reset on restart and are not shared between replicas.
- **Files stay on local disk.** The object store writes to `DATA_DIR`. MinIO and the S3 bucket are provisioned, but the application does not use them yet.
- **Injection detection is pattern based.** It catches known phrasing and is one layer, not a complete defence.
- **`/search` is keyword search.** It ranks passages of the contract text with BM25 and does not use pgvector or embeddings. The hybrid search above is still not on any request path.
- **The MCP endpoint has one shared token.** No per-user identity, scopes or expiry. The API behind it has no authentication, so on EKS it stays on a `ClusterIP` Service and the MCP server is the only door.
- **Present but not connected.** The repository has API-key authentication (`core/auth.py`), PII detection (`core/pii_detection.py`), A/B experiment helpers (`core/experiments.py`) and a tool allowlist gateway (`tools/`). None of them is wired into the API routes yet.
- **Local demo defaults.** The container runs as root, the chart and Compose files carry demo database credentials, and the Terraform root passes the database URL to the task as an environment value.
- **PDF input is text only.** Scanned PDFs without a text layer produce no contract text.

## Documentation

- [docs/architecture.md](docs/architecture.md): components and what is built
- [docs/data-flow.md](docs/data-flow.md): ingestion and brief request step by step
- [docs/local-development.md](docs/local-development.md): Compose and Helm workflows
- [docs/evals.md](docs/evals.md): the eval corpus, how it is scored and its limits
- [docs/runbook.md](docs/runbook.md): operating the stack
- [mcp-server/README.md](mcp-server/README.md): the MCP server, its tools, configuration and security
- [docs/eks.md](docs/eks.md): running on Amazon EKS and what CI checks
- [docs/threat-model.md](docs/threat-model.md): risks and which mitigations exist

## Roadmap

- [x] PDF parsing with PyMuPDF
- [x] Embeddings and pgvector indexing at ingestion
- [x] Hybrid search implementation (vector plus PostgreSQL full-text rank)
- [x] Ollama routing with retry and circuit breaker
- [x] Background document processing with a job queue
- [x] Database migrations with Alembic
- [x] Eval harness with budgets, tolerance bands and a regression check
- [x] Quote check: a citation must quote text found in its document
- [x] Synthetic eval corpus with a held-out split and a CI gate
- [x] Terraform for VPC, ALB, ECS, RDS and S3
- [x] Next.js UI sources
- [x] MCP server with read-only tools, bearer authentication, metrics and traces
- [x] Helm values and a manual workflow for Amazon EKS
- [ ] OAuth for the MCP endpoint
- [ ] Use hybrid search in the brief path
- [ ] Run the corpus eval with a model and record the scores
- [ ] Read and write files through S3 or MinIO
- [ ] Connect authentication and per-tenant limits to the routes
- [ ] Route to the OpenAI client by quality and budget
- [ ] OCR for scanned PDFs

## License

Copyright 2025-2026 Ahmed Badawy. Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0-only). You may use, change and share it under those terms, and if you run a changed version as a network service you must offer its source to the users of that service. See [LICENSE](LICENSE).
