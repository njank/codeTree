"""stdio process lifecycle and the deprecations audit (step 6).

The 2026-07-28 stdio binding says a server SHOULD exit promptly when stdin
closes, and MUST NOT write anything to stdout that is not an MCP message.
Stateless clients restart stdio servers more freely than session-based ones
did, so this path runs more often than it used to. None of it is observable
from inside the process, so these tests drive a real subprocess.
"""

import os
import sqlite3
import subprocess
import sys
import time

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware

from codetree.server import create_server

EXIT_BUDGET_S = 15.0
"""Generous: this asserts "promptly", not a performance target. Measured
locally at 0.26s after ready and 1.27s mid-index."""


def _repo(tmp_path, files=8):
    for i in range(files):
        (tmp_path / f"m{i}.py").write_text(f"def f{i}(a, b):\n    return a + b\n")
    return tmp_path


def _spawn(root):
    return subprocess.Popen(
        [sys.executable, "-m", "codetree", "--root", str(root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _close_and_wait(proc):
    """Close stdin and return how long the process took to exit."""
    started = time.perf_counter()
    proc.stdin.close()
    try:
        proc.wait(timeout=EXIT_BUDGET_S * 2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail(f"server did not exit within {EXIT_BUDGET_S * 2}s of stdin close")
    return time.perf_counter() - started


def _drain(proc):
    return (proc.stdout.read().decode(errors="replace"),
            proc.stderr.read().decode(errors="replace"))


class TestStdinCloseShutdown:

    def test_exits_promptly_when_stdin_closes_after_startup(self, tmp_path):
        proc = _spawn(_repo(tmp_path))
        time.sleep(3.0)  # let indexing finish
        elapsed = _close_and_wait(proc)
        _drain(proc)
        assert proc.returncode == 0
        assert elapsed < EXIT_BUDGET_S

    def test_exits_promptly_when_stdin_closes_during_startup(self, tmp_path):
        """Background indexing runs on a daemon thread; it must not hold the
        process open when the client goes away mid-index."""
        proc = _spawn(_repo(tmp_path, files=40))
        time.sleep(0.2)
        elapsed = _close_and_wait(proc)
        _drain(proc)
        assert elapsed < EXIT_BUDGET_S

    def test_graph_store_is_left_clean(self, tmp_path):
        """close_all_stores() runs at exit, so SQLite checkpoints and
        removes its -wal/-shm sidecars instead of leaving them behind."""
        root = _repo(tmp_path)
        proc = _spawn(root)
        time.sleep(3.0)
        _close_and_wait(proc)
        _drain(proc)

        store_dir = root / ".codetree"
        assert store_dir.is_dir()
        leftovers = [f for f in os.listdir(store_dir) if f.endswith(("-wal", "-shm"))]
        assert not leftovers, f"stale SQLite sidecars: {leftovers}"

        con = sqlite3.connect(store_dir / "graph.db")
        try:
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            con.close()


class TestStdioStreamHygiene:

    def test_stdout_carries_nothing_but_mcp(self, tmp_path):
        """MUST NOT write anything to stdout that is not a valid MCP
        message. With no client speaking, that means nothing at all."""
        proc = _spawn(_repo(tmp_path))
        time.sleep(3.0)
        _close_and_wait(proc)
        stdout, _ = _drain(proc)
        assert stdout == "", f"non-MCP output on stdout: {stdout[:200]!r}"

    def test_stderr_is_not_buried_under_the_sdk_banner(self, tmp_path):
        """stderr is the Claude Desktop server log we read probe lines out
        of. FastMCP's ASCII banner is ~1.2KB of noise per start."""
        proc = _spawn(_repo(tmp_path))
        time.sleep(3.0)
        _close_and_wait(proc)
        _, stderr = _drain(proc)
        assert "╭" not in stderr, "FastMCP banner is back on stderr"
        assert "[codetree] starting:" in stderr
        assert "[codetree] ready in" in stderr


class _CaptureDiscover(Middleware):
    def __init__(self):
        self.result = None

    async def on_discover(self, context, call_next):
        result = await call_next(context)
        self.result = result.model_dump(by_alias=True, exclude_none=True)
        return result


class TestDeprecationsAudit:
    """codeTree adopts none of the features SEP-2577 deprecated. What we
    advertise is not entirely up to us, though: FastMCP derives capabilities
    from the handlers it registers and splices the MCP Apps extension in
    unconditionally. These tests pin the current wire truth so an SDK bump
    that changes it is visible rather than silent."""

    @pytest.mark.anyio
    async def test_we_advertise_no_deprecated_feature_we_use(self, sample_repo):
        mcp = create_server(str(sample_repo))
        capture = _CaptureDiscover()
        mcp.add_middleware(capture)
        async with Client(mcp) as client:
            await client.list_tools()
        capabilities = capture.result["capabilities"]

        # Roots and sampling are client capabilities and server-initiated
        # requests respectively; a server advertising either would be wrong,
        # and both are deprecated besides.
        assert "roots" not in capabilities
        assert "sampling" not in capabilities
        assert capabilities["tools"] is not None

    @pytest.mark.anyio
    async def test_capabilities_we_do_not_implement_are_the_sdks_doing(self, sample_repo):
        """Known and accepted, not a defect of ours: FastMCP registers
        prompts/list, resources/list and logging/setLevel handlers for every
        server, and `get_capabilities` derives the advertisement from the
        handler table. `io.modelcontextprotocol/ui` is hardcoded. None of it
        is reachable through a FastMCP constructor argument, and patching the
        SDK to hide it would be worse than the cosmetic problem it solves.

        If this test starts failing, FastMCP changed and the audit note in
        docs/mcp5/upgrade-plan.md should be revisited."""
        mcp = create_server(str(sample_repo))
        capture = _CaptureDiscover()
        mcp.add_middleware(capture)
        async with Client(mcp) as client:
            await client.list_tools()
        capabilities = capture.result["capabilities"]

        assert "logging" in capabilities        # deprecated by SEP-2577, unused by us
        assert "prompts" in capabilities        # we register none
        assert "resources" in capabilities      # we register none
        assert "io.modelcontextprotocol/ui" in capabilities.get("extensions", {})

    @pytest.mark.anyio
    async def test_stdio_still_serves_both_eras(self, sample_repo):
        """Only HTTP+SSE was deprecated. stdio stays first class, and one
        server answers modern and legacy clients alike."""
        for mode in ("auto", "legacy"):
            mcp = create_server(str(sample_repo))
            async with Client(mcp, mode=mode) as client:
                assert await client.list_tools()


class TestErrorSemantics:
    """Tool execution errors must be flagged `isError: true` so the client
    feeds them back for self-correction, rather than arriving as an ordinary
    answer that happens to read like a complaint."""

    @pytest.mark.anyio
    async def test_missing_file_is_flagged_as_an_error(self, sample_repo):
        async with Client(create_server(str(sample_repo))) as client:
            result = await client.call_tool(
                "get_file_skeleton", {"file_path": "ghost.py"}, raise_on_error=False)
        assert result.is_error is True
        assert "not found" in result.content[0].text.lower()

    @pytest.mark.anyio
    async def test_path_traversal_is_flagged_as_an_error(self, sample_repo):
        async with Client(create_server(str(sample_repo))) as client:
            result = await client.call_tool(
                "get_file_skeleton", {"file_path": "../../etc/passwd"},
                raise_on_error=False)
        assert result.is_error is True
        assert "denied" in result.content[0].text

    @pytest.mark.anyio
    async def test_message_text_is_preserved_verbatim(self, sample_repo):
        """ToolError messages reach the client unmasked, so the model reads
        the same words as before; only the flag changed."""
        async with Client(create_server(str(sample_repo))) as client:
            result = await client.call_tool(
                "get_symbol", {"file_path": "calculator.py", "symbol_name": "nope"},
                raise_on_error=False)
        assert result.content[0].text == "Symbol 'nope' not found in calculator.py"

    @pytest.mark.anyio
    async def test_an_empty_result_is_not_an_error(self, sample_repo):
        """find_tests finding nothing is an answer, not a failure. Flagging
        it would teach the model to retry a question already answered."""
        async with Client(create_server(str(sample_repo))) as client:
            result = await client.call_tool(
                "find_tests", {"file_path": "calculator.py", "symbol_name": "add"},
                raise_on_error=False)
        assert result.is_error is False

    @pytest.mark.anyio
    async def test_batch_tools_keep_partial_results(self, sample_repo):
        """One bad path in a batch must not discard the others, so the batch
        tools report per item and stay non-error."""
        async with Client(create_server(str(sample_repo))) as client:
            result = await client.call_tool(
                "get_skeletons", {"file_paths": ["calculator.py", "../escape.py"]},
                raise_on_error=False)
        text = result.content[0].text
        assert result.is_error is False
        assert "Calculator" in text, "lost the good file's result"
        assert "denied" in text, "did not report the bad path"
