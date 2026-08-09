"""Server identity and tool annotations, as a client sees them.

`serverInfo`, `instructions` and the per-tool behaviour annotations all
travel in `server/discover` (and the legacy `initialize` result). None of
them has an in-process symptom when wrong, so they are asserted on the wire.
"""

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware

import codetree
from codetree.server import INSTRUCTIONS, READ_ONLY_TOOL, create_server


class _CaptureDiscover(Middleware):
    def __init__(self):
        self.result = None

    async def on_discover(self, context, call_next):
        result = await call_next(context)
        self.result = result.model_dump(by_alias=True, exclude_none=True)
        return result


async def _discover(mcp):
    capture = _CaptureDiscover()
    mcp.add_middleware(capture)
    async with Client(mcp) as client:
        await client.list_tools()
    return capture.result


class TestServerVersion:

    @pytest.mark.anyio
    async def test_reports_codetree_version_not_the_sdks(self, sample_repo):
        """Before this, serverInfo carried FastMCP's version (4.0.0b5) as
        codeTree's own, because no version was passed."""
        result = await _discover(create_server(str(sample_repo)))
        info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
        assert info["name"] == "codetree"
        assert info["version"] == codetree.__version__

    def test_version_has_a_single_source_of_truth(self):
        """pyproject reads the version from codetree/__init__.py, so the two
        cannot drift apart again (they had: 0.1.0 vs 0.2.0)."""
        from importlib.metadata import version
        assert version("mcp-server-codetree") == codetree.__version__


class TestInstructions:

    @pytest.mark.anyio
    async def test_instructions_reach_the_client(self, sample_repo):
        result = await _discover(create_server(str(sample_repo)))
        assert result.get("instructions") == INSTRUCTIONS

    @pytest.mark.anyio
    async def test_instructions_cover_the_conventions_agents_get_wrong(self, sample_repo):
        result = await _discover(create_server(str(sample_repo)))
        text = result["instructions"]
        assert "get_repository_map" in text     # where to start
        assert "resolve_symbol" in text         # disambiguating a bare name
        assert "index_status" in text           # the retry contract
        assert "read-only" in text


class TestToolAnnotations:

    @pytest.mark.anyio
    async def test_every_tool_is_annotated_read_only(self, sample_repo):
        """Nothing in codeTree writes, so no tool should provoke a
        confirmation prompt. A sessionless client can call a tool as its
        first message, which makes the hint worth more than it used to be."""
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            tools = await client.list_tools()

        assert tools
        unannotated = [t.name for t in tools if t.annotations is None]
        assert not unannotated, f"tools with no annotations: {unannotated}"

        not_read_only = [t.name for t in tools if not t.annotations.read_only_hint]
        assert not not_read_only, f"tools not marked read-only: {not_read_only}"

    @pytest.mark.anyio
    async def test_index_status_is_annotated_too(self, sample_repo):
        """index_status bypasses the _tool() wrapper on purpose, so it is
        the one tool that can silently miss the shared annotations."""
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
        annotations = tools["index_status"].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True

    @pytest.mark.anyio
    async def test_hints_match_the_shared_declaration(self, sample_repo):
        mcp = create_server(str(sample_repo))
        async with Client(mcp) as client:
            tool = (await client.list_tools())[0]
        assert tool.annotations.idempotent_hint is READ_ONLY_TOOL["idempotentHint"]
        assert tool.annotations.open_world_hint is READ_ONLY_TOOL["openWorldHint"]
        assert tool.annotations.destructive_hint is READ_ONLY_TOOL["destructiveHint"]
