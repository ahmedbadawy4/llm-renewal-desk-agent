from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Histogram, generate_latest

TOOL_CALLS = Counter(
    "mcp_tool_calls_total",
    "Tool calls by tool and outcome (ok, tool_error, failed)",
    labelnames=("tool", "outcome"),
)
TOOL_LATENCY = Histogram(
    "mcp_tool_latency_seconds",
    "Tool call latency",
    labelnames=("tool",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
)
UPSTREAM_REQUESTS = Counter(
    "mcp_upstream_requests_total",
    "Requests to the Renewal Desk API by endpoint and result (HTTP status, or timeout/unreachable)",
    labelnames=("endpoint", "result"),
)
AUTH_FAILURES = Counter("mcp_auth_failures_total", "Requests to the MCP endpoint without a valid bearer token")


@contextmanager
def track_tool(tool: str) -> Iterator[None]:
    """Count the call and time it. A ToolError counts as tool_error, any other exception as failed."""
    from mcp.server.mcpserver.exceptions import ToolError

    started = time.perf_counter()
    outcome = "ok"
    try:
        yield
    except ToolError:
        outcome = "tool_error"
        raise
    except BaseException:
        outcome = "failed"
        raise
    finally:
        TOOL_CALLS.labels(tool=tool, outcome=outcome).inc()
        TOOL_LATENCY.labels(tool=tool).observe(time.perf_counter() - started)


def render() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
