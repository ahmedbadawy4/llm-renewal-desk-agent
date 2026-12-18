from __future__ import annotations

from typing import Any

import httpx2
from opentelemetry import propagate

from . import metrics


class ApiError(Exception):
    """A failed call to the Renewal Desk API. The message is safe to show to the model."""


class RenewalApi:
    """Read-only client for the Renewal Desk API. It sends the current trace context with every request."""

    def __init__(
        self,
        base_url: str,
        timeout_s: float = 90.0,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url
        self._timeout_s = timeout_s
        self._transport = transport

    async def brief(self, vendor_id: str) -> dict[str, Any]:
        return await self._request("POST", "/renewal-brief", "renewal_brief", params={"vendor_id": vendor_id}, json={"refresh": False})

    async def search(self, vendor_id: str, query: str, top_k: int) -> dict[str, Any]:
        return await self._request("GET", "/search", "search", params={"vendor_id": vendor_id, "query": query, "top_k": top_k})

    async def jobs(self, vendor_id: str | None) -> dict[str, Any]:
        params = {"vendor_id": vendor_id} if vendor_id else None
        return await self._request("GET", "/jobs", "jobs", params=params)

    async def _request(
        self,
        method: str,
        path: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        propagate.inject(headers)
        try:
            async with httpx2.AsyncClient(base_url=self._base_url, timeout=self._timeout_s, transport=self._transport) as http:
                response = await http.request(method, path, params=params, json=json, headers=headers)
        except httpx2.TimeoutException as exc:
            metrics.UPSTREAM_REQUESTS.labels(endpoint=endpoint, result="timeout").inc()
            raise ApiError(f"The renewal desk API did not answer within {self._timeout_s:g} seconds.") from exc
        except httpx2.TransportError as exc:
            metrics.UPSTREAM_REQUESTS.labels(endpoint=endpoint, result="unreachable").inc()
            raise ApiError("The renewal desk API is unreachable.") from exc

        metrics.UPSTREAM_REQUESTS.labels(endpoint=endpoint, result=str(response.status_code)).inc()
        if response.status_code in (400, 404, 422):
            raise ApiError(f"The renewal desk API rejected the request: {_detail(response)}")
        if response.status_code >= 400:
            raise ApiError(f"The renewal desk API failed with status {response.status_code}.")
        body = response.json()
        if not isinstance(body, dict):
            raise ApiError("The renewal desk API returned an unexpected response.")
        return body


def _detail(response: httpx2.Response) -> str:
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return "; ".join(
            f"{'.'.join(str(p) for p in item.get('loc', []))}: {item.get('msg', '')}" for item in detail if isinstance(item, dict)
        )
    return f"status {response.status_code}"
