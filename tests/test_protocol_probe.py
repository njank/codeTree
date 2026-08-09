"""Tests for the MCP protocol-era probe.

The probe is the instrument that tells us when a client moves to the
stateless 2026-07-28 spec. Its failure mode is silence, which reads exactly
like "no modern clients yet", so these tests assert the hooks actually fire
rather than merely that they exist.
"""

import pytest
from fastmcp import Client, FastMCP

from codetree.server import MODERN_ERA_FLOOR, _ProtocolProbe, create_server


def _probe_server():
    """A minimal server carrying a probe with a captured sink."""
    lines: list[str] = []
    mcp = FastMCP("probe-under-test")
    mcp.add_middleware(_ProtocolProbe(sink=lines.append))

    @mcp.tool()
    def ping() -> str:
        return "pong"

    return mcp, lines


async def _drive(mcp, tool_name="ping"):
    """Run a client through the server the way a real client would."""
    async with Client(mcp) as client:
        await client.list_tools()
        await client.call_tool(tool_name, {})


class TestProbeFires:

    @pytest.mark.anyio
    async def test_logs_the_negotiated_era(self):
        mcp, lines = _probe_server()
        await _drive(mcp)
        era_lines = [x for x in lines if x.startswith("serving protocolVersion=")]
        assert era_lines, f"on_request hook never fired; captured: {lines}"
        assert "era) to client=" in era_lines[0]

    @pytest.mark.anyio
    async def test_era_matches_what_the_client_negotiated(self):
        """An in-process fastmcp Client speaks the modern spec, so the probe
        must say so. If FastMCP's default era ever moves, this fails loudly
        instead of the probe quietly mislabelling traffic."""
        mcp, lines = _probe_server()
        await _drive(mcp)
        era_line = next(x for x in lines if x.startswith("serving protocolVersion="))
        assert "(modern era)" in era_line
        assert MODERN_ERA_FLOOR in era_line

    @pytest.mark.anyio
    async def test_discover_hook_fires(self):
        """server/discover is the modern-era probe. On FastMCP 3.x the base
        class never calls this hook and the assertion below would fail,
        which is the intended signal that the SDK moved."""
        mcp, lines = _probe_server()
        await _drive(mcp)
        assert "client sent server/discover" in lines

    @pytest.mark.anyio
    async def test_era_line_is_logged_once_per_client(self):
        """stdio is one client per process. Several requests must not turn
        the log into one line per tool call."""
        mcp, lines = _probe_server()
        await _drive(mcp)
        era_lines = [x for x in lines if x.startswith("serving protocolVersion=")]
        assert len(era_lines) == 1, f"expected one era line, got {era_lines}"

    @pytest.mark.anyio
    async def test_probe_never_breaks_a_request(self):
        """A probe that raises must not take the request down with it."""
        mcp, lines = _probe_server()

        def exploding_sink(_message):
            raise RuntimeError("sink is broken")

        mcp.add_middleware(_ProtocolProbe(sink=exploding_sink))
        async with Client(mcp) as client:
            assert (await client.call_tool("ping", {})).content[0].text == "pong"


class TestProbeInstalled:

    @pytest.mark.anyio
    async def test_create_server_installs_the_probe(self, sample_repo, capsys):
        """The unit tests above exercise the probe class. This one proves
        create_server actually wires it up, which is the part that silently
        regresses."""
        mcp = create_server(str(sample_repo))
        capsys.readouterr()  # discard startup logging
        await _drive(mcp, tool_name="index_status")
        assert "serving protocolVersion=" in capsys.readouterr().err


class TestLegacyEra:
    """Claude Desktop still opens with `initialize` today, so the legacy
    path is the one currently in production. `mode="legacy"` pins a client
    to that handshake."""

    @pytest.mark.anyio
    async def test_initialize_hook_still_fires(self):
        mcp, lines = _probe_server()
        async with Client(mcp, mode="legacy") as client:
            await client.call_tool("ping", {})
        assert any(x.startswith("client initialize: protocolVersion=") for x in lines), lines
        assert any(x.startswith("negotiated protocolVersion=") for x in lines), lines

    @pytest.mark.anyio
    async def test_legacy_client_is_labelled_legacy(self):
        """The era line must not call a 2025-era client modern. This is the
        assertion that would have caught an initialize-only probe reporting
        nothing at all."""
        mcp, lines = _probe_server()
        async with Client(mcp, mode="legacy") as client:
            await client.call_tool("ping", {})
        era_line = next(x for x in lines if x.startswith("serving protocolVersion="))
        assert "(legacy era)" in era_line, era_line
        assert MODERN_ERA_FLOOR not in era_line

    @pytest.mark.anyio
    async def test_discover_hook_silent_on_legacy(self):
        mcp, lines = _probe_server()
        async with Client(mcp, mode="legacy") as client:
            await client.call_tool("ping", {})
        assert "client sent server/discover" not in lines

    @pytest.mark.anyio
    async def test_legacy_logs_one_era_line_with_a_real_client(self):
        """The `initialize` request arrives before the session knows who the
        client is. That must not produce a `client=?/?` line alongside the
        real one."""
        mcp, lines = _probe_server()
        async with Client(mcp, mode="legacy") as client:
            await client.call_tool("ping", {})
            await client.call_tool("ping", {})
        era_lines = [x for x in lines if x.startswith("serving protocolVersion=")]
        assert len(era_lines) == 1, era_lines
        assert "client=?/?" not in era_lines[0]
