import pytest

from src.app.agent import runner


@pytest.fixture(autouse=True)
def _no_trace_storage(monkeypatch):
    # Traces go to PostgreSQL. No test reads them, and with no database running each
    # write would wait for the connection pool timeout.
    monkeypatch.setattr(runner.core_debug, "record_trace", lambda *args, **kwargs: None)
