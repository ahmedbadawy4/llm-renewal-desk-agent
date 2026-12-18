from __future__ import annotations

import logging

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import metrics
from .api import RenewalApi
from .auth import BearerAuthMiddleware
from .config import Settings
from .server import build_server

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")


def _allowed_hosts(extra: tuple[str, ...]) -> list[str]:
    hosts: list[str] = []
    for host in (*_LOCAL_HOSTS, *extra):
        hosts.extend((host, f"{host}:*"))
    return hosts


async def healthz(request: Request) -> Response:
    return JSONResponse({"status": "ok"})


async def prometheus(request: Request) -> Response:
    payload, content_type = metrics.render()
    return Response(payload, media_type=content_type)


def create_app(settings: Settings | None = None, api: RenewalApi | None = None) -> Starlette:
    """Build the ASGI app: the MCP endpoint at /mcp (bearer token), plus /healthz and /metrics."""
    settings = settings or Settings.from_env()
    api = api or RenewalApi(settings.api_base_url, settings.api_timeout_s)
    mcp = build_server(api)

    # Stateless JSON responses: a request needs no session, so any replica can answer it and no sticky routing is needed.
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=_allowed_hosts(settings.allowed_hosts)),
    )
    app.add_route("/healthz", healthz, methods=["GET"])
    app.add_route("/metrics", prometheus, methods=["GET"])
    if settings.auth_token:
        app.add_middleware(BearerAuthMiddleware, token=settings.auth_token)
    else:
        logger.warning("MCP_ALLOW_ANONYMOUS=true: the MCP endpoint accepts requests without a token")
    return app
