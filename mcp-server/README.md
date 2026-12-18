# Renewal Desk MCP server

An [MCP](https://modelcontextprotocol.io) server that lets an agent read renewal data through three tools. It is a thin adapter over the Renewal Desk API: it holds no database connection and no files, and it calls the API over HTTP. Built with the MCP Python SDK 2.3 and served over Streamable HTTP.

## Tools

All three are annotated read-only.

| Tool | Arguments | Calls | Returns |
| --- | --- | --- | --- |
| `get_renewal_brief` | `vendor_id` | `POST /renewal-brief` (never with `refresh`) | The cited brief. The first call for a vendor generates it, later calls return the cached one |
| `search_contract` | `vendor_id`, `query`, `top_k` (1 to 20, default 5) | `GET /search` | Contract passages with their clause heading, best first (BM25 keyword search) |
| `list_ingestion_jobs` | `vendor_id` (optional) | `GET /jobs` | File-processing jobs and their status |

There is no ingest tool and no tool that forces a new model call, so an agent cannot write data or run up model cost by looping. `vendor_id` must match `[A-Za-z0-9_.-]{1,128}`; anything else is refused before the API is called. An API failure comes back as a tool error with a short message (status 400, 404 and 422 carry the API's detail; 5xx, timeouts and connection errors do not leak the response body).

## Run it

```bash
cd mcp-server
pip install --require-hashes -r requirements.txt
PYTHONPATH=src MCP_AUTH_TOKEN="$(openssl rand -hex 24)" RENEWAL_API_URL=http://localhost:8000 python -m renewal_mcp
```

The endpoint is `http://localhost:8080/mcp`. `GET /healthz` and `GET /metrics` need no token.

| Variable | Default | Meaning |
| --- | --- | --- |
| `MCP_AUTH_TOKEN` | none | Bearer token, at least 24 characters. The server refuses to start without it |
| `MCP_ALLOW_ANONYMOUS` | `false` | `true` starts without a token. Local use only |
| `RENEWAL_API_URL` | `http://localhost:8000` | Where the API is |
| `MCP_ALLOWED_HOSTS` | none | Comma-separated host names accepted in the `Host` header, in addition to localhost. The chart fills this in |
| `API_TIMEOUT_S` | `90` | Timeout of one API call. A first brief generates with the model |
| `PORT` | `8080` | Listen port |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Export spans over OTLP/HTTP when set |

Connect a client with the token in the `Authorization` header:

```python
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

async with httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"}, timeout=httpx2.Timeout(30, read=300)) as http:
    async with Client(streamable_http_client("http://localhost:8080/mcp", http_client=http)) as client:
        found = await client.call_tool("search_contract", {"vendor_id": "vendor_123", "query": "liability cap"})
```

## Security

- **Bearer token on `/mcp`.** One shared token, compared in constant time. A missing or wrong token gets `401` with a `WWW-Authenticate` header and is counted in `mcp_auth_failures_total`. This is a static secret, not OAuth: there is no per-user identity, scope or expiry (see Limits).
- **Host allowlist.** The SDK's DNS-rebinding protection is on. Requests whose `Host` header is not localhost or in `MCP_ALLOWED_HOSTS` get `421`.
- **Read-only by construction.** Only `GET` calls and the cached-brief `POST` go to the API.
- **Image.** Runs as UID 10001, installs only hash-pinned dependencies. In the chart the pod has a read-only root filesystem, all capabilities dropped, the `RuntimeDefault` seccomp profile and no service account token.
- **The API has no authentication of its own.** In the chart the API Service is `ClusterIP` on EKS and the MCP server is the only authenticated way in. The optional NetworkPolicy limits the MCP pods' egress to the API, the OTel collector and DNS.

## Observability

- `GET /metrics`: `mcp_tool_calls_total{tool,outcome}` (`ok`, `tool_error`, `failed`), `mcp_tool_latency_seconds{tool}`, `mcp_upstream_requests_total{endpoint,result}` (HTTP status, `timeout` or `unreachable`) and `mcp_auth_failures_total`. The chart adds a Prometheus scrape job.
- Traces: the SDK creates a span per MCP message (`tools/call get_renewal_brief`, with the `gen_ai.*` attributes). The server sends the current trace context to the API in a `traceparent` header and the API continues it, so a tool call and the API spans of the same request (`retrieval`, `llm_call`, `validation`, `response_build`) share one trace id. Unit tests cover both ends of that hand-over.

## Scaling

The app runs with `stateless_http=True` and `json_response=True`: every request is self-contained, so any replica can answer it and the load balancer needs no sticky sessions. The chart runs two replicas by default.

## Tests

```bash
pip install --require-hashes -r requirements-dev.txt
ruff check . && ruff format --check . && mypy && pytest
```

The unit tests drive the tools with the SDK's in-memory client and the HTTP app through an ASGI transport (token, host allowlist, a real MCP session). `e2e/check_deployment.py` runs the same kind of checks against a deployed server; CI runs it against the Helm release on a kind cluster.

Dependencies are pinned with hashes. To change them, edit `requirements.in` and run `uv pip compile requirements.in -o requirements.txt --generate-hashes --universal --python-version 3.11` (and the same for `requirements-dev.in`).

## Limits

- One shared bearer token. Per-user OAuth (the SDK supports a token verifier and protected-resource metadata) is not set up.
- `search_contract` is keyword search over the contract text the brief is built from. It does not use the pgvector hybrid search, which the API does not use on any request path either.
- The brief is generated by the model the API is configured with. With `LLM_PROVIDER=mock` it is fixed data.
