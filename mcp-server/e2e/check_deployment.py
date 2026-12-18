"""Check a running MCP server through its public endpoint with a real MCP client.

Usage: MCP_URL=http://localhost:8080 MCP_TOKEN=... python e2e/check_deployment.py

Run by CI against the Helm release on a kind cluster. It exits non-zero on the first failed check.
"""

from __future__ import annotations

import asyncio
import os
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BASE_URL = os.environ.get("MCP_URL", "http://localhost:8080").rstrip("/")
TOKEN = os.environ["MCP_TOKEN"]
VENDOR = os.environ.get("VENDOR_ID", "vendor_123")
TIMEOUT = httpx2.Timeout(30, read=300)


def check(condition: bool, message: str) -> None:
    print(("ok    " if condition else "FAIL  ") + message, flush=True)
    if not condition:
        sys.exit(1)


async def main() -> None:
    async with httpx2.AsyncClient(timeout=TIMEOUT) as anonymous:
        health = await anonymous.get(f"{BASE_URL}/healthz")
        check(health.status_code == 200, "GET /healthz answers without a token")
        refused = await anonymous.post(
            f"{BASE_URL}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"accept": "application/json, text/event-stream"},
        )
        check(refused.status_code == 401, "POST /mcp without a token is refused with 401")
        wrong = await anonymous.post(f"{BASE_URL}/mcp", json={}, headers={"authorization": "Bearer wrong-token"})
        check(wrong.status_code == 401, "POST /mcp with a wrong token is refused with 401")

    async with httpx2.AsyncClient(headers={"authorization": f"Bearer {TOKEN}"}, timeout=TIMEOUT) as http:
        async with Client(streamable_http_client(f"{BASE_URL}/mcp", http_client=http)) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            check(sorted(tools) == ["get_renewal_brief", "list_ingestion_jobs", "search_contract"], "tools/list returns the three tools")
            check(all(t.annotations and t.annotations.read_only_hint for t in tools.values()), "every tool is annotated read-only")

            found = await client.call_tool("search_contract", {"vendor_id": VENDOR, "query": "liability cap", "top_k": 3})
            results = (found.structured_content or {}).get("results", [])
            check(not found.is_error and bool(results), "search_contract finds passages in the contract")
            check("2x the annual license fee" in results[0]["text"], "the best passage is the liability clause")

            brief = await client.call_tool("get_renewal_brief", {"vendor_id": VENDOR})
            body = brief.structured_content or {}
            check(not brief.is_error and body.get("status") == "ok", "get_renewal_brief returns a brief through the API")
            check(bool(body.get("request_id")) and isinstance(body.get("brief"), dict), "the brief carries a request id and its sections")

            jobs = await client.call_tool("list_ingestion_jobs", {})
            check(not jobs.is_error and "jobs" in (jobs.structured_content or {}), "list_ingestion_jobs returns the job list")

            bad = await client.call_tool("search_contract", {"vendor_id": "../etc/passwd", "query": "fees"})
            check(bad.is_error is True, "a vendor id with path characters is refused")

    async with httpx2.AsyncClient(timeout=TIMEOUT) as anonymous:
        metrics = (await anonymous.get(f"{BASE_URL}/metrics")).text
    for expected in (
        'mcp_tool_calls_total{outcome="ok",tool="search_contract"}',
        'mcp_tool_calls_total{outcome="ok",tool="get_renewal_brief"}',
        'mcp_upstream_requests_total{endpoint="search",result="200"}',
        "mcp_auth_failures_total 2.0",
    ):
        check(expected in metrics, f"/metrics has {expected}")


asyncio.run(main())
