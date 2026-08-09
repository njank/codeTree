"""Background startup: handshake immediately, tools gate on index readiness."""
import time
import pytest
from codetree.server import create_server


from tests.mcp_compat import tool_fn as _tool_fn


def test_background_tools_block_until_ready(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    t0 = time.perf_counter()
    mcp = create_server(str(tmp_path), background=True)
    create_time = time.perf_counter() - t0
    # create_server must return without waiting for indexing
    assert create_time < 5.0
    # first tool call blocks until the index is ready, then answers correctly
    result = _tool_fn(mcp, "get_file_skeleton")("calc.py")
    assert "add" in result
    # dict-returning tools work too
    status = _tool_fn(mcp, "index_status")()
    assert status["graph_exists"] is True
    assert status["status"] == "ready"


def test_index_status_reports_indexing_without_blocking(tmp_path, monkeypatch):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    # slow the build down so we can observe the indexing state
    import codetree.server as srv
    import time as _time
    orig_build = srv.Indexer.build

    def slow_build(self, *args, **kwargs):
        _time.sleep(1.0)
        return orig_build(self, *args, **kwargs)

    monkeypatch.setattr(srv.Indexer, "build", slow_build)
    mcp = create_server(str(tmp_path), background=True)
    status = _tool_fn(mcp, "index_status")()
    assert status["status"] == "indexing"
    # once a gated tool returns, the probe must report ready
    _tool_fn(mcp, "get_file_skeleton")("calc.py")
    assert _tool_fn(mcp, "index_status")()["status"] == "ready"


def test_background_startup_failure_reported_not_hung(tmp_path):
    # a FILE as root: .codetree can't be created -> graph store open fails
    bad_root = tmp_path / "not_a_dir"
    bad_root.write_text("i am a file")
    mcp = create_server(str(bad_root), background=True)
    result = _tool_fn(mcp, "get_file_skeleton")("calc.py")
    assert "startup failed" in result
    status = _tool_fn(mcp, "index_status")()
    assert "startup failed" in status["error"]


def test_synchronous_startup_failure_still_raises(tmp_path):
    bad_root = tmp_path / "not_a_dir"
    bad_root.write_text("i am a file")
    with pytest.raises(Exception):
        create_server(str(bad_root))


# ─── bounded ready-wait ───────────────────────────────────────────────────────

def _slow_build(monkeypatch, seconds):
    """Make indexing take `seconds` so a call can arrive mid-index."""
    import codetree.server as srv
    import time as _time
    orig = srv.Indexer.build

    def slow(self, *args, **kwargs):
        _time.sleep(seconds)
        return orig(self, *args, **kwargs)

    monkeypatch.setattr(srv.Indexer, "build", slow)


class TestBoundedReadyWait:
    """A gated tool must not hang into the client's own timeout. The modern
    era has no handshake grace period, so the first message can be a
    tools/call while indexing still runs."""

    def test_returns_retry_hint_instead_of_blocking(self, tmp_path, monkeypatch):
        import codetree.server as srv
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        _slow_build(monkeypatch, 3.0)
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 0.2)

        mcp = create_server(str(tmp_path), background=True)
        t0 = time.perf_counter()
        result = _tool_fn(mcp, "get_file_skeleton")("calc.py")
        waited = time.perf_counter() - t0

        assert waited < 2.0, f"gave up too late: waited {waited:.1f}s"
        assert "still indexing" in result
        assert "index_status" in result

    def test_hint_is_not_phrased_as_an_error(self, tmp_path, monkeypatch):
        """The model should retry, not report a failure to the user."""
        import codetree.server as srv
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        _slow_build(monkeypatch, 3.0)
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 0.2)

        mcp = create_server(str(tmp_path), background=True)
        result = _tool_fn(mcp, "get_file_skeleton")("calc.py")
        assert "not an error" in result
        assert "startup failed" not in result

    def test_dict_tools_get_a_structured_signal(self, tmp_path, monkeypatch):
        import codetree.server as srv
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        _slow_build(monkeypatch, 3.0)
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 0.2)

        mcp = create_server(str(tmp_path), background=True)
        result = _tool_fn(mcp, "get_repository_map")()
        assert result["status"] == "indexing"
        assert result["retry"] is True
        assert "error" not in result

    def test_startup_failure_still_reads_as_an_error(self, tmp_path, monkeypatch):
        """The retry path must not swallow a genuine failure."""
        import codetree.server as srv
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 5.0)
        bad_root = tmp_path / "not_a_dir"
        bad_root.write_text("i am a file")

        mcp = create_server(str(bad_root), background=True)
        result = _tool_fn(mcp, "get_file_skeleton")("calc.py")
        assert "startup failed" in result
        assert "still indexing" not in result

    def test_index_status_answers_while_a_tool_is_gated(self, tmp_path, monkeypatch):
        """index_status is the readiness probe: it must stay answerable
        while other tools are waiting on the index."""
        import codetree.server as srv
        import threading
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        _slow_build(monkeypatch, 2.0)
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 5.0)

        mcp = create_server(str(tmp_path), background=True)
        gated = threading.Thread(
            target=lambda: _tool_fn(mcp, "get_file_skeleton")("calc.py"), daemon=True)
        gated.start()
        time.sleep(0.3)

        t0 = time.perf_counter()
        status = _tool_fn(mcp, "index_status")()
        assert time.perf_counter() - t0 < 0.5
        assert status["status"] == "indexing"
        gated.join(timeout=10)

    def test_ready_path_is_not_slowed_down(self, tmp_path):
        """The bound must cost nothing once the index is built."""
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        mcp = create_server(str(tmp_path), background=True)
        _tool_fn(mcp, "get_file_skeleton")("calc.py")  # settle
        t0 = time.perf_counter()
        result = _tool_fn(mcp, "get_file_skeleton")("calc.py")
        assert time.perf_counter() - t0 < 0.5
        assert "add" in result

    def test_tool_answers_normally_once_indexing_finishes(self, tmp_path, monkeypatch):
        import codetree.server as srv
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        _slow_build(monkeypatch, 1.0)
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 0.1)

        mcp = create_server(str(tmp_path), background=True)
        assert "still indexing" in _tool_fn(mcp, "get_file_skeleton")("calc.py")
        monkeypatch.setattr(srv, "READY_TIMEOUT_S", 20.0)
        assert "add" in _tool_fn(mcp, "get_file_skeleton")("calc.py")
