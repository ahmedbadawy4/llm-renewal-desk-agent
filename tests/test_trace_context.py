from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace

from src.app.core.middleware import TraceContextMiddleware

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(TraceContextMiddleware)

    @app.get("/trace-id")
    def trace_id() -> dict[str, str]:
        return {"trace_id": format(trace.get_current_span().get_span_context().trace_id, "032x")}

    return app


def test_request_with_traceparent_joins_the_callers_trace():
    resp = TestClient(_app()).get("/trace-id", headers={"traceparent": TRACEPARENT})
    assert resp.json() == {"trace_id": TRACE_ID}


def test_request_without_traceparent_has_no_remote_trace():
    resp = TestClient(_app()).get("/trace-id")
    assert resp.json() == {"trace_id": "0" * 32}


def test_brief_spans_join_the_callers_trace(monkeypatch):
    """A request with a traceparent header makes the runner's spans children of the caller's span."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from src.app.agent import runner
    from src.app.main import create_app

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    exporter = InMemorySpanExporter()
    processor = SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)

    def unreachable(*args, **kwargs):
        raise RuntimeError("model unreachable")

    # The runner falls back to a brief built from the extracted facts, so the spans are the same as in normal use.
    monkeypatch.setattr(runner, "_call_llm", unreachable)
    try:
        resp = TestClient(create_app()).post(
            "/renewal-brief",
            params={"vendor_id": "vendor_trace_test"},
            json={"refresh": True},
            headers={"traceparent": TRACEPARENT},
        )
        assert resp.status_code == 200
        spans = {s.name: s for s in exporter.get_finished_spans()}
    finally:
        processor.shutdown()

    retrieval = spans["retrieval"]
    assert format(retrieval.context.trace_id, "032x") == TRACE_ID
    assert format(retrieval.parent.span_id, "016x") == "00f067aa0ba902b7"
