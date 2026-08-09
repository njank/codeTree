"""Cooperative cancellation for long analyses.

A cancelled request is never answered, so none of this is visible to the
client. What it buys is CPU: without it, a cancelled `detect_clones` on a
large repo keeps a core busy for its full run. Measured on FastMCP 4.0.0b5
before this landed: a 6 s tool ran all 6 s after the client cancelled at
0.5 s.

The mechanism leans on the shape of the `notifications/cancelled` message,
which is undocumented and was found by inspection. These tests are what
turns an SDK change from a silent regression into a red suite.
"""

import asyncio
import time

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import Middleware

from codetree.cancellation import CANCELLED_REQUESTS, CancelRegistry, CancelledWork
from codetree.server import _CancelWatch, _cancelled_request_id, create_server


@pytest.fixture(autouse=True)
def _clean_registry():
    CANCELLED_REQUESTS.clear()
    yield
    CANCELLED_REQUESTS.clear()


class TestCancelRegistry:

    def test_records_and_reports_by_id(self):
        registry = CancelRegistry()
        registry.cancel(7)
        assert registry.is_cancelled(7)
        assert not registry.is_cancelled(8)

    def test_is_bounded(self):
        """Ids only grow within a process, so the registry must not."""
        registry = CancelRegistry(limit=10)
        for i in range(50):
            registry.cancel(i)
        assert registry.is_cancelled(49)
        assert not registry.is_cancelled(0), "old ids should be forgotten"

    def test_cancelling_twice_is_harmless(self):
        registry = CancelRegistry()
        registry.cancel(1)
        registry.cancel(1)
        assert registry.is_cancelled(1)


class TestNotificationShape:
    """`_cancelled_request_id` reads an undocumented message shape."""

    def test_reads_the_dict_shape_fastmcp_delivers(self):
        assert _cancelled_request_id({"requestId": 4, "reason": "x"}) == 4

    def test_reads_a_snake_case_dict(self):
        assert _cancelled_request_id({"request_id": 4}) == 4

    def test_reads_a_model_with_params(self):
        class Params:
            request_id = 9

        class Message:
            params = Params()

        assert _cancelled_request_id(Message()) == 9

    def test_unknown_shape_yields_none_rather_than_raising(self):
        assert _cancelled_request_id(object()) is None


def _cancellable_server():
    """A server whose tool reports how far it got before stopping."""
    state = {"iterations": 0, "stopped_early": False}
    mcp = FastMCP("cancel-under-test")
    mcp.add_middleware(_CancelWatch())

    @mcp.tool()
    def slow_scan() -> str:
        from codetree.server import _cancel_check
        should_stop = _cancel_check()
        for i in range(60):
            time.sleep(0.05)
            state["iterations"] = i + 1
            if should_stop():
                state["stopped_early"] = True
                raise CancelledWork("slow_scan cancelled")
        return "done"

    return mcp, state


class TestCooperativeStop:

    @pytest.mark.anyio
    async def test_work_stops_soon_after_the_client_cancels(self):
        mcp, state = _cancellable_server()
        async with Client(mcp) as client:
            call = asyncio.create_task(client.call_tool("slow_scan", {}))
            await asyncio.sleep(0.5)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            for _ in range(40):
                await asyncio.sleep(0.1)
                if state["stopped_early"]:
                    break

        assert state["stopped_early"], "tool ran to completion despite cancellation"
        assert state["iterations"] < 60, "no CPU was actually saved"

    @pytest.mark.anyio
    async def test_the_watch_records_the_cancelled_id(self):
        mcp, _state = _cancellable_server()
        async with Client(mcp) as client:
            call = asyncio.create_task(client.call_tool("slow_scan", {}))
            await asyncio.sleep(0.4)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await asyncio.sleep(0.5)

        assert CANCELLED_REQUESTS._ids, (
            "no request id captured: the notifications/cancelled message "
            "shape probably changed, see _cancelled_request_id"
        )


class TestCorrelation:
    """A bare 'something was cancelled' flag would abort work nobody asked
    to stop. Ids must be matched to the request that owns them."""

    def test_an_unrelated_request_is_unaffected(self):
        CANCELLED_REQUESTS.cancel(11)
        assert CANCELLED_REQUESTS.is_cancelled(11)
        assert not CANCELLED_REQUESTS.is_cancelled(12)

    @pytest.mark.anyio
    async def test_a_later_call_still_runs_after_an_earlier_cancel(self):
        """Ids increase per process, so a stale entry must not poison the
        next call."""
        mcp, state = _cancellable_server()
        async with Client(mcp) as client:
            call = asyncio.create_task(client.call_tool("slow_scan", {}))
            await asyncio.sleep(0.4)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await asyncio.sleep(1.0)

            state["iterations"] = 0
            state["stopped_early"] = False
            result = await client.call_tool("slow_scan", {})

        assert result.content[0].text == "done"
        assert state["stopped_early"] is False


class TestWiring:
    """The three slow tools accept the predicate. Without this the
    machinery above would be dead code."""

    @pytest.mark.parametrize("tool_name", ["detect_clones", "find_hot_paths",
                                           "get_change_impact"])
    @pytest.mark.anyio
    async def test_slow_tools_still_answer_normally(self, sample_repo, tool_name):
        args = {"symbol_query": "add"} if tool_name == "get_change_impact" else {}
        async with Client(create_server(str(sample_repo))) as client:
            result = await client.call_tool(tool_name, args, raise_on_error=False)
        assert result.is_error is False

    def test_analysis_functions_accept_should_stop(self, sample_repo):
        import inspect
        from codetree.graph.queries import GraphQueries
        from codetree.indexer import Indexer

        assert "should_stop" in inspect.signature(Indexer.detect_clones).parameters
        assert "should_stop" in inspect.signature(GraphQueries.find_hot_paths).parameters
        assert "should_stop" in inspect.signature(GraphQueries.change_impact).parameters

    def test_a_stopping_predicate_actually_halts_detect_clones(self, sample_repo):
        from codetree.indexer import Indexer
        indexer = Indexer(str(sample_repo))
        indexer.build()
        with pytest.raises(CancelledWork):
            indexer.detect_clones(should_stop=lambda: True)


class TestIdNormalisation:
    """The notification carries requestId as an int; Context.request_id is
    the same value as a str. Comparing them raw matches nothing, which makes
    the whole mechanism dead code without a single test failing."""

    def test_int_and_str_ids_are_the_same_request(self):
        registry = CancelRegistry()
        registry.cancel(3)
        assert registry.is_cancelled("3")

    def test_str_cancel_matches_int_query(self):
        registry = CancelRegistry()
        registry.cancel("4")
        assert registry.is_cancelled(4)
