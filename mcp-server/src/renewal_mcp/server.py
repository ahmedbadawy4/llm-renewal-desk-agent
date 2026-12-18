from __future__ import annotations

from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import metrics
from .api import ApiError, RenewalApi

INSTRUCTIONS = (
    "Tools for SaaS renewal decisions. get_renewal_brief returns a cited brief for one vendor. "
    "search_contract finds the contract passages behind a question. list_ingestion_jobs shows whether a vendor's files "
    "have been processed. All tools only read."
)

_READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)

VendorId = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$", description="Vendor identifier, for example vendor_123")
]


def build_server(api: RenewalApi) -> MCPServer:
    mcp = MCPServer("renewal-desk", instructions=INSTRUCTIONS)

    @mcp.tool(title="Get renewal brief", annotations=_READ_ONLY)
    async def get_renewal_brief(vendor_id: VendorId) -> dict[str, Any]:
        """Return the renewal brief for a vendor: renewal terms, pricing, usage, risk flags and a negotiation plan.

        Every section carries citations. The first call for a vendor generates the brief, later calls return it from the cache.
        """
        with metrics.track_tool("get_renewal_brief"):
            return await _call(api.brief(vendor_id))

    @mcp.tool(title="Search the contract", annotations=_READ_ONLY)
    async def search_contract(
        vendor_id: VendorId,
        query: Annotated[str, Field(min_length=2, max_length=200, description="Words to look for, for example 'liability cap'")],
        top_k: Annotated[int, Field(ge=1, le=20, description="Number of passages to return")] = 5,
    ) -> dict[str, Any]:
        """Keyword search over the vendor's contract. Returns the best matching passages with their clause heading, best first."""
        with metrics.track_tool("search_contract"):
            return await _call(api.search(vendor_id, query, top_k))

    @mcp.tool(title="List ingestion jobs", annotations=_READ_ONLY)
    async def list_ingestion_jobs(
        vendor_id: Annotated[str | None, Field(description="Only jobs of this vendor. Leave out for all vendors.")] = None,
    ) -> dict[str, Any]:
        """List the file-processing jobs and their status (pending, processing, completed, failed)."""
        with metrics.track_tool("list_ingestion_jobs"):
            return await _call(api.jobs(vendor_id))

    return mcp


async def _call(call: Any) -> dict[str, Any]:
    try:
        result: dict[str, Any] = await call
        return result
    except ApiError as exc:
        raise ToolError(str(exc)) from exc
