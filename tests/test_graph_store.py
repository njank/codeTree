import pytest
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from codetree.graph.store import GraphStore, SCHEMA_VERSION, _when_unlocked
from codetree.graph.models import SymbolNode, Edge


@pytest.fixture
def store():
    with tempfile.TemporaryDirectory() as tmp:
        s = GraphStore(tmp)
        s.open()
        yield s
        s.close()


class TestGraphStoreSchema:
    def test_creates_database_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = GraphStore(tmp)
            s.open()
            assert (Path(tmp) / ".codetree" / "graph.db").exists()
            s.close()

    def test_schema_version_stored(self, store):
        val = store.get_meta("schema_version")
        assert val == SCHEMA_VERSION

    def test_idempotent_open(self, store):
        # Opening twice should not fail
        store.close()
        store.open()
        assert store.get_meta("schema_version") == SCHEMA_VERSION


class TestSymbolCRUD:
    def test_upsert_and_get_symbol(self, store):
        sym = SymbolNode(
            qualified_name="calc.py::Calculator",
            name="Calculator",
            kind="class",
            file_path="calc.py",
            start_line=1,
            end_line=20,
        )
        store.upsert_symbol(sym)
        result = store.get_symbol("calc.py::Calculator")
        assert result is not None
        assert result.name == "Calculator"
        assert result.kind == "class"
        assert result.start_line == 1

    def test_upsert_overwrites(self, store):
        sym = SymbolNode(
            qualified_name="calc.py::add",
            name="add",
            kind="function",
            file_path="calc.py",
            start_line=1,
        )
        store.upsert_symbol(sym)
        sym.start_line = 10
        store.upsert_symbol(sym)
        result = store.get_symbol("calc.py::add")
        assert result.start_line == 10

    def test_get_missing_symbol(self, store):
        assert store.get_symbol("nonexistent") is None

    def test_symbols_by_name(self, store):
        store.upsert_symbol(SymbolNode("a.py::add", "add", "function", "a.py", 1))
        store.upsert_symbol(SymbolNode("b.py::add", "add", "function", "b.py", 5))
        store.upsert_symbol(SymbolNode("c.py::sub", "sub", "function", "c.py", 1))
        results = store.symbols_by_name("add")
        assert len(results) == 2
        assert {r.file_path for r in results} == {"a.py", "b.py"}

    def test_symbols_by_file(self, store):
        store.upsert_symbol(SymbolNode("a.py::Foo", "Foo", "class", "a.py", 1))
        store.upsert_symbol(SymbolNode("a.py::bar", "bar", "function", "a.py", 10))
        store.upsert_symbol(SymbolNode("b.py::baz", "baz", "function", "b.py", 1))
        results = store.symbols_by_file("a.py")
        assert len(results) == 2

    def test_delete_symbols_for_file(self, store):
        store.upsert_symbol(SymbolNode("a.py::Foo", "Foo", "class", "a.py", 1))
        store.upsert_symbol(SymbolNode("b.py::Bar", "Bar", "class", "b.py", 1))
        store.delete_symbols_for_file("a.py")
        assert store.get_symbol("a.py::Foo") is None
        assert store.get_symbol("b.py::Bar") is not None


class TestEdgeCRUD:
    def test_upsert_and_get_edges(self, store):
        store.upsert_edge(Edge("a.py::foo", "b.py::bar", "CALLS"))
        edges = store.edges_from("a.py::foo")
        assert len(edges) == 1
        assert edges[0].target_qn == "b.py::bar"
        assert edges[0].type == "CALLS"

    def test_edges_to(self, store):
        store.upsert_edge(Edge("a.py::foo", "b.py::bar", "CALLS"))
        store.upsert_edge(Edge("c.py::baz", "b.py::bar", "CALLS"))
        edges = store.edges_to("b.py::bar")
        assert len(edges) == 2

    def test_edges_filtered_by_type(self, store):
        store.upsert_edge(Edge("a.py::foo", "b.py::bar", "CALLS"))
        store.upsert_edge(Edge("a.py::foo", "b.py::bar", "IMPORTS"))
        assert len(store.edges_from("a.py::foo", edge_type="CALLS")) == 1
        assert len(store.edges_from("a.py::foo")) == 2


class TestReplaceEdges:
    CALL = Edge("a.py::foo", "b.py::bar", "CALLS")
    BACK = Edge("b.py::bar", "a.py::foo", "CALLS", weight=0.5)
    OTHER = Edge("a.py::foo", "c.py::baz", "CALLS")

    @staticmethod
    def rows(store):
        return store._conn.execute("SELECT rowid, source_qn, target_qn, type, weight FROM edges ORDER BY rowid").fetchall()

    def test_of_files_keeps_edges_that_only_end_there(self, store):
        store.upsert_edges([self.CALL, self.BACK])
        assert store.replace_edges([self.OTHER], ["a.py"]) == 1
        assert store.edges_from("a.py::foo") == [self.OTHER]
        assert store.edges_from("b.py::bar") == [self.BACK]

    def test_of_files_matches_the_exact_path(self, store):
        # '_' is a LIKE wildcard and LIKE folds ASCII case, neither may leak.
        others = [Edge(f"{path}::foo", "x.py::bar", "CALLS") for path in ("myXfile.py", "My_File.py", "my_file.py.bak", "my_file.pyx", "my_file.p")]
        store.upsert_edges([Edge("my_file.py::", "x.py::bar", "CALLS"), Edge("my_file.py::foo", "x.py::bar", "CALLS"), *others])
        assert store.replace_edges([], ["my_file.py"]) == 0
        assert store.edges_from("my_file.py::") == store.edges_from("my_file.py::foo") == []
        assert [store.edges_from(edge.source_qn) for edge in others] == [[edge] for edge in others]

    def test_of_the_repo(self, store):
        store.upsert_edges([self.CALL, self.BACK])
        assert store.replace_edges([self.OTHER]) == 1
        assert store.edges_from("a.py::foo") == [self.OTHER]
        assert store.edges_from("b.py::bar") == []

    @pytest.mark.parametrize("files", [None, ["a.py", "b.py"]])
    def test_writes_only_differences(self, store, files):
        store.upsert_edges([self.CALL, self.BACK])
        before = self.rows(store)
        assert store.replace_edges([self.BACK, self.CALL], files) == 0
        assert self.rows(store) == before
        assert store.replace_edges([self.BACK, self.CALL, self.OTHER], files) == 1
        assert self.rows(store)[:2] == before

    def test_type_and_weight_are_differences(self, store):
        store.upsert_edges([self.CALL])
        assert store.replace_edges([Edge("a.py::foo", "b.py::bar", "CALLS", weight=0.5)]) == 1
        assert [edge.weight for edge in store.edges_from("a.py::foo")] == [0.5]
        assert store.replace_edges([Edge("a.py::foo", "b.py::bar", "TESTS", weight=0.5)]) == 1
        assert [edge.type for edge in store.edges_from("a.py::foo")] == ["TESTS"]
        assert store.replace_edges([Edge("a.py::foo", "b.py::bar", "TESTS", weight=0.5), self.CALL]) == 1
        assert {edge.type for edge in store.edges_from("a.py::foo")} == {"CALLS", "TESTS"}

    def test_last_duplicate_wins(self, store):
        assert store.replace_edges([Edge("a.py::foo", "b.py::bar", "CALLS", weight=0.5), self.CALL]) == 1
        assert store.edges_from("a.py::foo") == [self.CALL]

    def test_follows_the_transaction(self, store):
        store.upsert_edges([self.CALL])
        store.begin()
        store.replace_edges([self.OTHER])
        store.rollback()
        assert store.edges_from("a.py::foo") == [self.CALL]
        store.replace_edges([self.OTHER])
        store.rollback()
        assert store.edges_from("a.py::foo") == [self.OTHER]


class TestTransactions:
    def test_rollback_discards_uncommitted_writes(self, store):
        store.upsert_edge(Edge("kept.py::a", "x.py::b", "CALLS"))
        store.begin()
        store.upsert_edge(Edge("dropped.py::a", "x.py::b", "CALLS"))
        store.rollback()
        assert len(store.edges_from("kept.py::a")) == 1
        assert store.edges_from("dropped.py::a") == []
        assert store._in_transaction is False


    def test_begin_waits_for_another_writer_and_sees_its_result(self, store):
        other = GraphStore(str(store._root))
        other.open()
        other._conn.execute("PRAGMA busy_timeout=0")
        seen = []

        def write():
            other.begin()
            seen.extend(entry["file_path"] for entry in other.all_files())
            other.commit()

        store.begin()
        store.upsert_file("a.py", "sha", "py", False)
        writer = threading.Thread(target=write)
        writer.start()
        writer.join(0.3)
        assert writer.is_alive()
        store.commit()
        writer.join(10)
        other.close()
        assert seen == ["a.py"]

    def test_store_can_be_closed_while_it_waits(self, store):
        other = GraphStore(str(store._root))
        other.open()
        other._conn.execute("PRAGMA busy_timeout=0")
        ended = threading.Event()

        def wait():
            try:
                other.begin()
            except Exception:
                ended.set()

        store.begin()
        threading.Thread(target=wait, daemon=True).start()
        time.sleep(0.2)
        closing = threading.Thread(target=other.close, daemon=True)
        closing.start()
        closing.join(5)
        assert not closing.is_alive() and ended.wait(5)
        store.rollback()

    def test_begin_gives_up_after_the_maximum_wait(self, store, monkeypatch):
        other = GraphStore(str(store._root))
        other.open()
        other._conn.execute("PRAGMA busy_timeout=0")
        monkeypatch.setattr(other, "_MAX_WAIT", 0)
        store.begin()
        with pytest.raises(sqlite3.OperationalError):
            other.begin()
        store.rollback()
        other.close()


def test_only_locks_are_waited_for():
    calls = []

    def fail():
        calls.append(1)
        raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(sqlite3.OperationalError):
        _when_unlocked(fail, 5)
    assert len(calls) == 1


def test_open_waits_while_another_server_creates_the_file(tmp_path):
    (tmp_path / ".codetree").mkdir()
    other = sqlite3.connect(tmp_path / ".codetree" / "graph.db", isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.3, other.execute, ["COMMIT"])
    release.start()
    store = GraphStore(str(tmp_path))
    try:
        store.open()
        assert store.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        release.join()
        store.close()
        other.close()


class TestIndexes:
    @pytest.mark.parametrize("column", ["source_qn", "target_qn"])
    def test_edges_of_a_symbol_are_found_without_reading_the_others(self, store, column):
        plan = store.execute(f"EXPLAIN QUERY PLAN SELECT * FROM edges WHERE {column}=? AND type=?", ("a.py::f", "CALLS")).fetchone()[3]
        assert f"({column}=? AND type=?)" in plan

    def test_existing_graph_gets_the_indexes(self, store):
        store.upsert_edge(Edge("a.py::f", "b.py::g", "CALLS"))
        for column in ("source", "target"):
            store.execute(f"DROP INDEX idx_edges_{column}_type")
            store.execute(f"CREATE INDEX idx_edges_{column} ON edges({column}_qn)")
        store.close()
        store.open()
        names = {row[0] for row in store.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert {"idx_edges_source_type", "idx_edges_target_type"} <= names
        assert not {"idx_edges_source", "idx_edges_target"} & names
        assert len(store.edges_to("b.py::g", "CALLS")) == 1


class TestFileCRUD:
    def test_upsert_and_get_file(self, store):
        store.upsert_file("calc.py", sha256="abc123", language="py", is_test=False)
        result = store.get_file("calc.py")
        assert result is not None
        assert result["sha256"] == "abc123"

    def test_get_missing_file(self, store):
        assert store.get_file("nope.py") is None

    def test_delete_file(self, store):
        store.upsert_file("calc.py", sha256="abc", language="py", is_test=False)
        store.delete_file("calc.py")
        assert store.get_file("calc.py") is None

    def test_all_files(self, store):
        store.upsert_file("a.py", sha256="a", language="py", is_test=False)
        store.upsert_file("b.py", sha256="b", language="py", is_test=True)
        files = store.all_files()
        assert len(files) == 2


class TestMeta:
    def test_set_and_get_meta(self, store):
        store.set_meta("tool_version", "0.2.0")
        assert store.get_meta("tool_version") == "0.2.0"

    def test_get_missing_meta(self, store):
        assert store.get_meta("nonexistent") is None


class TestStats:
    def test_stats(self, store):
        store.upsert_symbol(SymbolNode("a.py::foo", "foo", "function", "a.py", 1))
        store.upsert_symbol(SymbolNode("a.py::bar", "bar", "function", "a.py", 5))
        store.upsert_edge(Edge("a.py::foo", "a.py::bar", "CALLS"))
        store.upsert_file("a.py", sha256="x", language="py", is_test=False)
        stats = store.stats()
        assert stats["files"] == 1
        assert stats["symbols"] == 2
        assert stats["edges"] == 1


def test_schema_version_mismatch_clears_data(tmp_path):
    """Old-schema graphs (e.g. v1 backslash paths) must be dropped and rebuilt."""
    from codetree.graph.store import GraphStore, SCHEMA_VERSION
    from codetree.graph.models import SymbolNode

    store = GraphStore(str(tmp_path))
    store.open()
    store.begin()
    store.upsert_symbol(SymbolNode(
        qualified_name="a.py::fn", name="fn", kind="function",
        file_path="a.py", start_line=1, end_line=None, parent_qn=None,
        doc="", params="", is_test=False, is_entry_point=False))
    store.upsert_raw_links([("a.py", "digest", "{}")])
    store.commit()
    # simulate an old database
    store._conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    store._conn.commit()
    store.close()

    store2 = GraphStore(str(tmp_path))
    store2.open()
    assert store2.stats()["symbols"] == 0
    assert store2.raw_links() == store2.interfaces() == {}
    cur = store2._conn.execute("SELECT value FROM meta WHERE key='schema_version'")
    assert cur.fetchone()[0] == SCHEMA_VERSION
    store2.close()

class TestBatchWrites:
    def test_upsert_edges_last_duplicate_wins_like_row_by_row(self, store):
        store.upsert_edges([
            Edge("a.py::f", "b.py::g", "CALLS", weight=0.5),
            Edge("a.py::f", "b.py::g", "CALLS", weight=1.0),
        ])
        assert [e.weight for e in store.edges_from("a.py::f")] == [1.0]

    def test_batches_larger_than_one_statement(self, store):
        syms = [SymbolNode(f"m.py::f{i}", f"f{i}", "function", "m.py", i + 1, None) for i in range(500)]
        edges = [Edge(f"m.py::f{i}", f"m.py::f{i + 1}", "CALLS") for i in range(499)]
        store.upsert_symbols(syms)
        store.upsert_edges(edges)
        assert store.stats()["symbols"] == 500
        assert store.stats()["edges"] == 499

    def test_symbols_by_name_map_matches_symbols_by_name(self, store):
        store.upsert_symbols([
            SymbolNode("b.py::add", "add", "function", "b.py", 1, None),
            SymbolNode("a.py::add", "add", "function", "a.py", 3, None),
            SymbolNode("a.py::sub", "sub", "function", "a.py", 5, None),
        ])
        by_name = store.symbols_by_name_map()
        for name in ("add", "sub"):
            assert [s.qualified_name for s in by_name[name]] == [
                s.qualified_name for s in store.symbols_by_name(name)
            ]

    def test_empty_batches_are_noops(self, store):
        store.upsert_symbols([])
        store.upsert_edges([])
        store.upsert_files([])
        assert store.stats() == {"files": 0, "symbols": 0, "edges": 0}
