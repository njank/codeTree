"""--include / --exclude on top of upstream's file discovery (fork-only).

Upstream discovers files with `git ls-files` and falls back to walking the
tree. The fork's --include / --exclude used to live in its own walker; after
the merge they filter whatever discover_files() found. The older tests in
test_indexer.py run on plain directories, so they only cover the walk
fallback, while real database repos are git work trees. These cover git,
the walk, and upstream's on-demand parsing during the first index.
"""

import subprocess
import threading

import pytest
from fastmcp.exceptions import ToolError

from codetree import index_state
from codetree.indexer import Indexer
from codetree.server import create_server
from tests.mcp_compat import tool_fn


def _layout(root):
    (root / "src").mkdir()
    (root / "src" / "generated").mkdir()
    (root / "other").mkdir()
    (root / "src" / "core.py").write_text("def core():\n    return 1\n")
    (root / "src" / "generated" / "stub.py").write_text("def stub():\n    return 2\n")
    (root / "other" / "tool.py").write_text("def tool():\n    return 3\n")
    (root / "top.py").write_text("def top():\n    return 4\n")


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True,
                   capture_output=True)


@pytest.fixture
def git_repo(tmp_path):
    root = tmp_path / "gitrepo"
    root.mkdir()
    _layout(root)
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return root


@pytest.fixture
def plain_dir(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    _layout(root)
    return root


def _discovered(root, **filters):
    indexer = Indexer(root, **filters)
    return sorted(p.relative_to(root).as_posix() for p in indexer.discover_files())


@pytest.mark.parametrize("fixture", ["git_repo", "plain_dir"])
class TestFiltersOnBothDiscoveryPaths:

    def test_include_keeps_only_the_allow_listed_folder(self, request, fixture):
        root = request.getfixturevalue(fixture)
        assert _discovered(root, include=["src"]) == ["src/core.py", "src/generated/stub.py"]

    def test_exclude_drops_matching_paths(self, request, fixture):
        root = request.getfixturevalue(fixture)
        assert "src/generated/stub.py" not in _discovered(root, exclude=["src/generated/*"])

    def test_exclude_matches_file_names_case_insensitively(self, request, fixture):
        root = request.getfixturevalue(fixture)
        assert "other/tool.py" not in _discovered(root, exclude=["TOOL.PY"])

    def test_include_and_exclude_combine(self, request, fixture):
        root = request.getfixturevalue(fixture)
        found = _discovered(root, include=["src"], exclude=["src/generated/*"])
        assert found == ["src/core.py"]

    def test_no_filters_finds_everything(self, request, fixture):
        root = request.getfixturevalue(fixture)
        assert len(_discovered(root)) == 4


class TestGitSpecifics:

    def test_untracked_file_outside_include_stays_out(self, git_repo):
        (git_repo / "other" / "new.py").write_text("def new():\n    pass\n")
        assert "other/new.py" not in _discovered(git_repo, include=["src"])

    def test_untracked_file_inside_include_comes_in(self, git_repo):
        (git_repo / "src" / "new.py").write_text("def new():\n    pass\n")
        assert "src/new.py" in _discovered(git_repo, include=["src"])

    def test_gitignore_still_wins_inside_include(self, git_repo):
        (git_repo / ".gitignore").write_text("src/scratch.py\n")
        (git_repo / "src" / "scratch.py").write_text("def scratch():\n    pass\n")
        assert "src/scratch.py" not in _discovered(git_repo, include=["src"])


class TestThroughTheServer:

    def test_tools_cannot_see_files_outside_include(self, git_repo):
        mcp = create_server(str(git_repo), include=["src"])
        assert "core" in tool_fn(mcp, "get_file_skeleton")(file_path="src/core.py")
        with pytest.raises(ToolError, match="not found"):
            tool_fn(mcp, "get_file_skeleton")(file_path="other/tool.py")

    def test_on_demand_parsing_mid_index_respects_include(self, git_repo, monkeypatch):
        """Upstream parses single files on demand before the full index is
        ready. That path must not read a file --include left out."""
        release = threading.Event()
        original = Indexer.index_file

        def gated(self, path, mtime=None):
            if threading.current_thread().name == "codetree-index":
                release.wait(10)
            return original(self, path, mtime)

        monkeypatch.setattr(Indexer, "index_file", gated)
        monkeypatch.setattr(index_state, "WAIT_TIMEOUT", 0.3)
        mcp = create_server(str(git_repo), include=["src"], background=True)
        state = mcp._codetree_state
        try:
            assert state.files_ready.wait(10)
            assert not state.index_ready.is_set()
            assert "core" in tool_fn(mcp, "get_file_skeleton")(file_path="src/core.py")
            with pytest.raises(ToolError, match="not found"):
                tool_fn(mcp, "get_file_skeleton")(file_path="other/tool.py")
        finally:
            release.set()
            state._thread.join(15)
