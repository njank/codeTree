"""Cache hints and catalog determinism (SEP-2549).

The 2026-07-28 spec requires caching hints on `resultType: "complete"`
results from `server/discover` and `tools/list`, and asks servers to return
tools in a deterministic order so clients can cache the catalog and keep
upstream prompt caches stable. Both are wire-level promises with no
in-process symptom when broken, so they need assertions of their own.
"""

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware

from codetree.server import CATALOG_CACHE_TTL_S, create_server


class _CaptureDiscover(Middleware):
    """server/discover has no client-side accessor, so read it in flight."""

    def __init__(self):
        self.result = None

    async def on_discover(self, context, call_next):
        result = await call_next(context)
        self.result = result.model_dump(by_alias=True, exclude_none=True)
        return result


class TestToolsListCacheHints:

    @pytest.mark.anyio
    async def test_tools_list_carries_a_usable_ttl(self, sample_repo):
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            result = await client.list_tools_mcp()
        wire = result.model_dump(by_alias=True, exclude_none=True)

        assert wire["resultType"] == "complete"
        assert wire["ttlMs"] == CATALOG_CACHE_TTL_S * 1000
        # ttlMs 0 is the FastMCP default and is spec-legal, but it means
        # "immediately stale": the client re-fetches the catalog every time.
        assert wire["ttlMs"] > 0

    @pytest.mark.anyio
    async def test_tools_list_scope_is_public(self, sample_repo):
        """The catalog holds no repo-specific or per-caller data."""
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            result = await client.list_tools_mcp()
        assert result.model_dump(by_alias=True)["cacheScope"] == "public"


class TestDiscoverCacheHints:

    @pytest.mark.anyio
    async def test_discover_carries_the_same_hint(self, sample_repo):
        """The spec lists server/discover alongside tools/list, and FastMCP
        applies one server-level hint to every cacheable method."""
        capture = _CaptureDiscover()
        mcp = create_server(str(sample_repo))
        mcp.add_middleware(capture)
        async with Client(mcp) as client:
            await client.list_tools()

        assert capture.result is not None, "server/discover was never served"
        assert capture.result["resultType"] == "complete"
        assert capture.result["ttlMs"] == CATALOG_CACHE_TTL_S * 1000
        assert capture.result["cacheScope"] == "public"


class TestCatalogDeterminism:
    """A cache hint is only worth having if the cached thing is stable."""

    @pytest.mark.anyio
    async def test_order_is_stable_across_calls(self, sample_repo):
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            first = [t.name for t in await client.list_tools()]
            second = [t.name for t in await client.list_tools()]
        assert first == second

    @pytest.mark.anyio
    async def test_order_is_stable_across_servers(self, sample_repo, rich_py_repo):
        """Two processes over different repos must publish the same catalog
        in the same order, or a client's cached list is wrong for the next
        server it talks to."""
        async with Client(create_server(str(sample_repo))) as client:
            first = [t.name for t in await client.list_tools()]
        async with Client(create_server(str(rich_py_repo))) as client:
            second = [t.name for t in await client.list_tools()]
        assert first == second

    @pytest.mark.anyio
    async def test_catalog_is_complete_and_unique(self, sample_repo):
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            names = [t.name for t in await client.list_tools()]
        assert len(names) == len(set(names)), "duplicate tool names"
        assert "index_status" in names
        assert len(names) >= 23
