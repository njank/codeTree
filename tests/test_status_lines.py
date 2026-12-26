"""Status lines in the log, and git without the stdin of the server (fork-only)."""

import json
import os
import subprocess
import threading

import pytest

from codetree import index_state
from codetree.graph import git_analysis
from codetree.graph.builder import GraphBuilder
from codetree.graph.queries import GraphQueries
from codetree.graph.store import GraphStore
from codetree.index_state import IndexState
from codetree.indexer import Indexer


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / f"{name}.py").write_text(f"def {name}():\n    return helper()\n\ndef helper():\n    return 1\n")
    return root


def _start(repo) -> list[dict]:
    """Everything a server says about its status while it starts."""
    lines = []
    state = IndexState(repo, log=lines.append)
    state.build()
    state.close()
    return [json.loads(line.removeprefix("status ")) for line in lines if line.startswith("status ")]


def _steps(statuses):
    return list(dict.fromkeys(s["text"] for s in statuses))


def test_a_start_tells_its_steps_and_the_result(repo):
    said = _start(repo)
    assert _steps(said) == ["Finding files", "Indexing files", "Building graph", "Linking graph", "Saving graph", "3 files, 6 symbols, 3 edges"]
    assert [s["state"] for s in said] == ["busy"] * (len(said) - 1) + ["ok"]
    assert {s["copy"] for s in said} == {os.getpid()}
    assert len({s["since"] for s in said[:-1]}) == 1


def test_progress_counts_every_file_once(repo, monkeypatch):
    monkeypatch.setattr(index_state, "REPORT_INTERVAL", 0)

    def counts(step, said):
        return [(s["done"], s["total"]) for s in said if s["text"] == step and "done" in s]

    first = _start(repo)
    assert counts("Indexing files", first) == [(1, 3), (2, 3), (3, 3)]
    assert counts("Building graph", first) == counts("Linking graph", first) == [(0, 3), (1, 3), (2, 3)]

    # Unchanged files count when they are read from the cache, not when they are skipped.
    second = _start(repo)
    assert counts("Indexing files", second)[-3:] == [(1, 3), (2, 3), (3, 3)]
    assert counts("Building graph", second) == []
    assert second[-1]["state"] == "ok"


def test_progress_is_not_told_for_every_file(repo):
    said = _start(repo)
    assert [s["text"] for s in said].count("Indexing files") == 1


def test_the_client_is_named_as_soon_as_it_is_known(repo):
    lines = []
    state = IndexState(repo, log=lines.append)
    state.set_client("claude-ai")
    assert lines == []
    state.build()
    said = [line for line in lines if line.startswith("status ")]
    assert all('"client": "claude-ai"' in line for line in said)
    count = len(lines)
    state.set_client("claude-ai")
    assert len(lines) == count
    state.set_client("someone-else")
    assert lines[count:] == [said[-1].replace("claude-ai", "someone-else")]
    state.close()


def test_a_failed_graph_is_a_warning_and_a_failed_index_an_error(repo, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(GraphBuilder, "build", fail)
    said = _start(repo)
    assert (said[-1]["state"], said[-1]["text"]) == ("warning", "Graph build failed: disk full")

    monkeypatch.setattr(Indexer, "build", fail)
    said = _start(repo)
    assert (said[-1]["state"], said[-1]["text"]) == ("error", "Indexing failed: disk full")


def test_a_server_tells_that_it_waits_for_the_graph_of_another(repo):
    other = GraphStore(repo)
    other.open()
    other.begin()
    waiting = threading.Event()
    lines = []

    def log(line):
        lines.append(line)
        if "Waiting for the graph" in line:
            waiting.set()

    state = IndexState(repo, log=log)
    state.graph_store._conn.execute("PRAGMA busy_timeout = 0")
    state.start_background()
    assert waiting.wait(10)
    other.commit()
    other.close()
    assert state.graph_ready.wait(10)
    state._thread.join(10)
    state.close()
    assert '"state": "ok"' in [line for line in lines if line.startswith("status ")][-1]


def test_git_never_inherits_the_input_of_the_server(repo, monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd[0], kwargs.get("stdin")))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    Indexer(repo).discover_files()
    git_analysis.get_blame(str(repo), "a.py")
    GraphQueries(GraphStore(repo))._symbols_from_diff("working", str(repo))
    assert calls == [("git", subprocess.DEVNULL)] * 3
