import httpx2
import pytest
from mcp import Client
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import REGISTRY

from renewal_mcp.api import RenewalApi
from renewal_mcp.server import build_server

BRIEF = {"status": "ok", "request_id": "req-1", "brief": {"vendor_id": "vendor_123", "renewal_terms": {"auto_renew": True}}}
SEARCH = {
    "vendor_id": "vendor_123",
    "doc_id": "examples/sample_contract.pdf",
    "query": "liability",
    "results": [{"passage": 7, "heading": "4. LIABILITY", "text": "total liability shall not exceed 2x", "score": 2.1}],
}


def make_api(handler) -> RenewalApi:
    return RenewalApi("http://api.test", timeout_s=5, transport=httpx2.MockTransport(handler))


@pytest.fixture
def requests_seen() -> list[httpx2.Request]:
    return []


def calls(tool: str, outcome: str) -> float:
    return REGISTRY.get_sample_value("mcp_tool_calls_total", {"tool": tool, "outcome": outcome}) or 0.0


@pytest.mark.anyio
async def test_lists_three_read_only_tools():
    async with Client(build_server(make_api(lambda r: httpx2.Response(500))), raise_exceptions=True) as client:
        tools = (await client.list_tools()).tools
    assert sorted(t.name for t in tools) == ["get_renewal_brief", "list_ingestion_jobs", "search_contract"]
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)
    search = next(t for t in tools if t.name == "search_contract")
    assert search.input_schema["required"] == ["vendor_id", "query"]
    assert search.input_schema["properties"]["top_k"]["maximum"] == 20


@pytest.mark.anyio
async def test_get_renewal_brief_posts_to_the_api_without_refresh(requests_seen):
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(request)
        return httpx2.Response(200, json=BRIEF)

    async with Client(build_server(make_api(handler)), raise_exceptions=True) as client:
        result = await client.call_tool("get_renewal_brief", {"vendor_id": "vendor_123"})
    request = requests_seen[0]
    assert (request.method, request.url.path, request.url.params["vendor_id"]) == ("POST", "/renewal-brief", "vendor_123")
    assert request.content == b'{"refresh":false}'
    assert result.is_error is False
    assert result.structured_content == BRIEF


@pytest.mark.anyio
async def test_search_contract_passes_query_and_top_k(requests_seen):
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(request)
        return httpx2.Response(200, json=SEARCH)

    async with Client(build_server(make_api(handler)), raise_exceptions=True) as client:
        result = await client.call_tool("search_contract", {"vendor_id": "vendor_123", "query": "liability", "top_k": 3})
    params = requests_seen[0].url.params
    assert (requests_seen[0].url.path, params["query"], params["top_k"]) == ("/search", "liability", "3")
    assert result.structured_content == SEARCH


@pytest.mark.anyio
async def test_list_ingestion_jobs_with_and_without_vendor(requests_seen):
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(request)
        return httpx2.Response(200, json={"jobs": []})

    async with Client(build_server(make_api(handler)), raise_exceptions=True) as client:
        await client.call_tool("list_ingestion_jobs", {})
        await client.call_tool("list_ingestion_jobs", {"vendor_id": "vendor_123"})
    assert "vendor_id" not in requests_seen[0].url.params
    assert requests_seen[1].url.params["vendor_id"] == "vendor_123"


@pytest.mark.anyio
async def test_api_rejection_becomes_a_tool_error_the_model_can_read():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No contract text for this vendor"})

    before = calls("search_contract", "tool_error")
    async with Client(build_server(make_api(handler)), raise_exceptions=True) as client:
        result = await client.call_tool("search_contract", {"vendor_id": "nobody", "query": "fees"})
    assert result.is_error is True
    assert "No contract text for this vendor" in result.content[0].text
    assert calls("search_contract", "tool_error") == before + 1


@pytest.mark.anyio
async def test_server_error_does_not_leak_the_response_body():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="Traceback: secret internals")

    async with Client(build_server(make_api(handler)), raise_exceptions=True) as client:
        result = await client.call_tool("list_ingestion_jobs", {})
    assert result.is_error is True
    assert "secret internals" not in result.content[0].text
    assert "status 500" in result.content[0].text


@pytest.mark.anyio
async def test_timeout_and_unreachable_api_are_tool_errors():
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    def refused(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    async with Client(build_server(make_api(timeout)), raise_exceptions=True) as client:
        result = await client.call_tool("list_ingestion_jobs", {})
    assert result.is_error is True and "did not answer" in result.content[0].text

    async with Client(build_server(make_api(refused)), raise_exceptions=True) as client:
        result = await client.call_tool("list_ingestion_jobs", {})
    assert result.is_error is True and "unreachable" in result.content[0].text


@pytest.mark.anyio
@pytest.mark.parametrize("vendor_id", ["../etc/passwd", "a b", "", "x" * 200])
async def test_bad_vendor_ids_never_reach_the_api(vendor_id, requests_seen):
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(request)
        return httpx2.Response(200, json=BRIEF)

    async with Client(build_server(make_api(handler)), raise_exceptions=True) as client:
        result = await client.call_tool("get_renewal_brief", {"vendor_id": vendor_id})
    assert result.is_error is True
    assert requests_seen == []


@pytest.mark.anyio
async def test_tool_calls_are_counted():
    before = calls("list_ingestion_jobs", "ok")
    async with Client(build_server(make_api(lambda r: httpx2.Response(200, json={"jobs": []}))), raise_exceptions=True) as client:
        await client.call_tool("list_ingestion_jobs", {})
    assert calls("list_ingestion_jobs", "ok") == before + 1


@pytest.mark.anyio
async def test_current_trace_is_sent_to_the_api(requests_seen):
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(request)
        return httpx2.Response(200, json={"jobs": []})

    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("tool-call") as span:
        await make_api(handler).jobs(None)
    trace_id = format(span.get_span_context().trace_id, "032x")
    assert requests_seen[0].headers["traceparent"].split("-")[1] == trace_id
