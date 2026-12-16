"""What a tool says when the data it needs does not exist yet (fork-only).

Upstream answers a dict-returning tool that arrives during the first index
with `{"error": "codetree is still building ..."}`. To an agent an `error`
key reads as "the server failed", so a slow first index looked like a broken
server. The fork keeps the two cases apart:

- still building: `{"status": <phase>, "retry": True, "detail": <message>}`
- the build failed: `{"error": <message>}`, as upstream

String tools return upstream's message unchanged in both cases. Lifecycle
coverage (bounded waits, progress, on-demand parsing) lives in upstream's
tests/test_async_startup.py; this file only pins the fork's divergence.
"""

import subprocess
import threading

import pytest

from codetree import index_state
from codetree.indexer import Indexer
from codetree.server import create_server
from tests.mcp_compat import tool_fn


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitignore").write_text(".codetree/\n")
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef helper():\n    return add(1, 2)\n")
    return root


@pytest.fixture
def gate(monkeypatch):
    """Hold the background indexing thread until released; join it after."""
    release = threading.Event()
    started = []
    original_index_file = Indexer.index_file
    original_start = index_state.IndexState.start_background

    def gated_index_file(self, path, mtime=None):
        if threading.current_thread().name == "codetree-index":
            release.wait(10)
        return original_index_file(self, path, mtime)

    def tracking_start(self):
        started.append(self)
        original_start(self)

    monkeypatch.setattr(Indexer, "index_file", gated_index_file)
    monkeypatch.setattr(index_state.IndexState, "start_background", tracking_start)
    monkeypatch.setattr(index_state, "WAIT_TIMEOUT", 0.3)
    yield release
    release.set()
    for state in started:
        if state._thread is not None:
            state._thread.join(15)


DICT_GRAPH_TOOLS = ["get_repository_map", "search_graph", "get_change_impact"]


class TestStillBuilding:

    @pytest.mark.parametrize("tool_name", DICT_GRAPH_TOOLS)
    def test_dict_tools_signal_retry_not_error(self, repo, gate, tool_name):
        mcp = create_server(str(repo), background=True)
        assert mcp._codetree_state.files_ready.wait(10)

        result = tool_fn(mcp, tool_name)()

        assert "error" not in result, f"{tool_name} reported a running build as an error"
        assert result["retry"] is True
        assert result["status"] in ("discovering", "indexing", "building_graph")
        assert "still building" in result["detail"]
        assert "index_status" in result["detail"]

    def test_resolve_symbol_signals_retry_not_error(self, repo, gate):
        mcp = create_server(str(repo), background=True)
        assert mcp._codetree_state.files_ready.wait(10)

        result = tool_fn(mcp, "resolve_symbol")(query="add")

        assert "error" not in result
        assert result["retry"] is True

    def test_string_tools_keep_upstreams_message(self, repo, gate):
        mcp = create_server(str(repo), background=True)
        assert mcp._codetree_state.files_ready.wait(10)

        result = tool_fn(mcp, "find_references")(symbol_name="add")

        assert "still building the repository index" in result
        assert "Retry" in result


class TestBuildFailed:

    def test_dict_tools_keep_the_error_key(self, repo, monkeypatch):
        """The retry shape must never hide a real failure."""
        def boom(self, *args, **kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(Indexer, "build", boom)
        mcp = create_server(str(repo), background=True)
        state = mcp._codetree_state
        assert state.graph_ready.wait(10)
        state._thread.join(10)

        result = tool_fn(mcp, "get_repository_map")()

        assert "disk on fire" in result["error"]
        assert "retry" not in result


class TestBackslashPathsDuringIndexing:
    """Agents pass `src\\mod.py` as well as `src/mod.py`. Index keys are POSIX
    (indexer._norm_rel). Upstream's on-demand parsing matched the raw argument
    against the discovered set, so a backslash path looked like a file that
    does not exist, but only while the first index was still running."""

    def test_single_file_tool_accepts_backslash_path_mid_index(self, repo, gate):
        (repo / "pkg").mkdir()
        (repo / "pkg" / "mod.py").write_text("def nested():\n    return 1\n")
        mcp = create_server(str(repo), background=True)
        state = mcp._codetree_state
        assert state.files_ready.wait(10)
        assert not state.index_ready.is_set(), "the gate should hold the full index back"

        result = tool_fn(mcp, "get_file_skeleton")(file_path="pkg\\mod.py")

        assert "nested" in result
