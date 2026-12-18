from __future__ import annotations

import hmac

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import metrics


class BearerAuthMiddleware:
    """Require `Authorization: Bearer <token>` on the MCP endpoint. Other paths (health, metrics) are left open."""

    def __init__(self, app: ASGIApp, token: str, protected_path: str = "/mcp") -> None:
        self.app = app
        self._token = token.encode()
        self._protected_path = protected_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(self._protected_path):
            await self.app(scope, receive, send)
            return

        scheme, _, supplied = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(supplied.strip().encode(), self._token):
            await self.app(scope, receive, send)
            return

        metrics.AUTH_FAILURES.inc()
        response = JSONResponse(
            {"error": "invalid_token", "error_description": "A valid bearer token is required"},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="renewal-desk-mcp", error="invalid_token"'},
        )
        await response(scope, receive, send)
