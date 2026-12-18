from __future__ import annotations

from typing import Awaitable, Callable

from fastapi import Request, Response, status
from fastapi.responses import JSONResponse
from opentelemetry import context as otel_context
from opentelemetry import propagate
from starlette.middleware.base import BaseHTTPMiddleware

from . import metrics
from .rate_limit import get_rate_limiter


class MetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        path = request.url.path
        method = request.method
        timer = metrics.RequestTimer(path=path, method=method)
        response: Response | None = None
        try:
            response = await call_next(request)
            return response
        finally:
            status_code = getattr(response, "status_code", 500)
            metrics.REQUEST_COUNTER.labels(path=path, method=method, status=str(status_code)).inc()
            timer.observe()


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, max_requests: int = 100, window_seconds: int = 60) -> None:
        super().__init__(app)
        self.rate_limiter = get_rate_limiter(max_requests, window_seconds)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        client_ip = request.client.host if request.client else "unknown"
        identifier = f"{client_ip}:{request.url.path}"

        if not self.rate_limiter.is_allowed(identifier):
            # Return the response instead of raising: an HTTPException raised
            # inside BaseHTTPMiddleware is not handled by FastAPI's exception
            # handlers and would surface as a 500.
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={"detail": "Rate limit exceeded"},
            )

        return await call_next(request)


class TraceContextMiddleware(BaseHTTPMiddleware):
    """Continue the caller's trace: a request with a W3C `traceparent` header becomes part of that trace."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        token = otel_context.attach(propagate.extract(dict(request.headers)))
        try:
            return await call_next(request)
        finally:
            otel_context.detach(token)
