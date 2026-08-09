"""A temporary repo directory that closes codetree's graph store on exit.

`create_server()` opens a SQLite handle on `<root>/.codetree/graph.db` and
holds it for the life of the process. Windows refuses to delete a file
while a handle on it is open, so wrapping `create_server()` in a plain
`tempfile.TemporaryDirectory()` fails on cleanup with
`WinError 32: the process cannot access the file`. Linux unlinks open
files without complaint, which is why a Linux-only CI never saw it.

`temp_repo()` closes every store this process opened before removing the
directory. It yields a `str`, so it is a drop-in replacement for
`tempfile.TemporaryDirectory()`:

    with temp_repo() as tmp:
        p = Path(tmp)
        ...
        mcp = create_server(str(p))

The closing is the point; the removal is best effort. What the suite
actually asserts is that no store outlives the block, which
`test_server.py::test_temp_repo_closes_graph_store` checks directly.
"""

import contextlib
import shutil
import tempfile

from codetree.server import close_all_stores


@contextlib.contextmanager
def temp_repo():
    """Yield a temporary directory path, closing graph stores on exit."""
    tmp = tempfile.mkdtemp()
    try:
        yield tmp
    finally:
        close_all_stores()
        shutil.rmtree(tmp, ignore_errors=True)
