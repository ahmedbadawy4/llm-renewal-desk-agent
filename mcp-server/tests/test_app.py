import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from prometheus_client import REGISTRY

from renewal_mcp.api import RenewalApi
from renewal_mcp.app import create_app
from renewal_mcp.config import Settings

TOKEN = "s3cret-token-" + "x" * 20
SEARCH = {"vendor_id": "vendor_123", "doc_id": "contract", "query": "fees", "results": []}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def settings(**overrides) -> Settings:
    base = {
        "api_base_url": "http://api.test",
        "auth_token": TOKEN,
        "allowed_hosts": (),
        "api_timeout_s": 5.0,
        "port": 8080,
        "log_level": "INFO",
    }
    return Settings(**{**base, **overrides})


def make_app(**overrides):
    api = RenewalApi("http://api.test", 5, transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json=SEARCH)))
    return create_app(settings(**overrides), api)


async def http_client(app, base_url="http://localhost", **kwargs) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=base_url, **kwargs)


def auth_failures() -> float:
    return REGISTRY.get_sample_value("mcp_auth_failures_total") or 0.0


@pytest.mark.anyio
async def test_health_and_metrics_need_no_token():
    app = make_app()
    async with app.router.lifespan_context(app), await http_client(app) as http:
        assert (await http.get("/healthz")).json() == {"status": "ok"}
        metrics = await http.get("/metrics")
    assert metrics.status_code == 200
    assert "mcp_tool_calls_total" in metrics.text


@pytest.mark.anyio
@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer wrong"}, {"authorization": f"Basic {TOKEN}"}, {"authorization": TOKEN}])
async def test_mcp_endpoint_refuses_missing_or_wrong_token(headers):
    app = make_app()
    before = auth_failures()
    async with app.router.lifespan_context(app), await http_client(app) as http:
        response = await http.post("/mcp", json=INIT, headers={**MCP_HEADERS, **headers})
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert auth_failures() == before + 1


@pytest.mark.anyio
async def test_unknown_host_header_is_refused():
    app = make_app()
    async with app.router.lifespan_context(app), await http_client(app, base_url="http://evil.example.com") as http:
        response = await http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 421


@pytest.mark.anyio
async def test_configured_host_is_accepted():
    app = make_app(allowed_hosts=("mcp.example.com",))
    async with app.router.lifespan_context(app), await http_client(app, base_url="http://mcp.example.com") as http:
        response = await http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200


@pytest.mark.anyio
async def test_client_lists_and_calls_tools_over_http_with_the_token():
    app = make_app()
    async with app.router.lifespan_context(app), await http_client(app, headers={"authorization": f"Bearer {TOKEN}"}) as http:
        async with Client(streamable_http_client("http://localhost/mcp", http_client=http)) as client:
            names = sorted(t.name for t in (await client.list_tools()).tools)
            result = await client.call_tool("search_contract", {"vendor_id": "vendor_123", "query": "fees"})
    assert names == ["get_renewal_brief", "list_ingestion_jobs", "search_contract"]
    assert result.structured_content == SEARCH


@pytest.mark.anyio
async def test_anonymous_mode_serves_without_a_token():
    app = make_app(auth_token=None)
    async with app.router.lifespan_context(app), await http_client(app) as http:
        response = await http.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert response.status_code == 200
