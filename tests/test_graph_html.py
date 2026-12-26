"""scripts/build_graph_html.py: the JSON must hold everything graph.db holds, and the viewer is only copied."""

import base64
import gzip
import importlib.util
import json
import re
import sqlite3
from pathlib import Path

import pytest

from codetree.graph.builder import GraphBuilder
from codetree.graph.models import Edge, SymbolNode, make_qualified_name
from codetree.graph.store import GraphStore

SCRIPTS = Path(__file__).parent.parent / "scripts"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


html = load_script("build_graph_html")


def write_graph(root, files, edges=()):
    """Create root/.codetree/graph.db from {path: [(kind, name, parent, line)]} and [(source, target, type, weight)]."""
    store = GraphStore(str(root))
    store.open()
    for path, symbols in files.items():
        store.upsert_file(path, "sha", path.rsplit(".", 1)[-1], False)
        for kind, name, parent, line in symbols:
            qn = make_qualified_name(path, name, parent)
            parent_qn = make_qualified_name(path, parent) if parent else None
            store.upsert_symbol(SymbolNode(qn, name, kind, path, line, None, parent_qn, f"doc {name}", f"({name})"))
            if parent:
                store.upsert_edge(Edge(parent_qn, qn, "CONTAINS"))
    for edge in edges:
        store.upsert_edge(Edge(*edge))
    store.set_meta("last_indexed_at", "0")
    store.close()


def export(*roots):
    graph = html.Graph()
    for root in roots:
        graph.add_repo(root.name, root / ".codetree" / "graph.db", [])
    graph.link_unresolved()
    return Exported(html.to_json(graph, "test"))


class Exported:
    """Readable access to the columns of the JSON."""

    def __init__(self, data):
        self.data = data
        self.names = data["nodes"]["name"]

    def node(self, name, kind=None):
        hits = [i for i, n in enumerate(self.names) if n == name and (kind is None or self.kind(i) == kind)]
        assert len(hits) == 1, f"{name}: {len(hits)} nodes"
        return hits[0]

    def kind(self, node):
        return self.data["kinds"][self.data["nodes"]["kind"][node]]["id"]

    def parent(self, node):
        parent = self.data["nodes"]["parent"][node]
        return self.names[parent] if parent >= 0 else None

    def flags(self, node):
        return self.data["nodes"]["flags"][node]

    def places(self, node):
        start = sum(self.data["nodes"]["places"][:node])
        rows = range(start, start + self.data["nodes"]["places"][node])
        places = self.data["places"]
        return [(self.data["files"]["path"][places["file"][r]], places["line"][r]) for r in rows]

    def calls(self, node, relation="CALLS"):
        found = set()
        for group in self.data["edges"]:
            if self.data["relations"][group["relation"]]["id"] != relation:
                continue
            at = 0
            for source, count in zip(group["source"], group["count"]):
                if source == node:
                    found.update(group["target"][at:at + count])
                at += count
        return found


@pytest.fixture
def plsql(tmp_path):
    root = tmp_path / "all-db"
    root.mkdir()
    write_graph(root, {
        "plsql/Pkg.pks": [("class", "Pkg", None, 1), ("method", "Run", "Pkg", 5), ("method", "Log", "Pkg", 9)],
        "plsql/Pkg.pkb": [("class", "Pkg", None, 1), ("method", "run", "Pkg", 20), ("method", "Log", "Pkg", 40), ("method", "check", "run", 22), ("method", "check", "Pkg", 60)],
        "plsql/Other.pkb": [("class", "Other", None, 1), ("method", "Start", "Other", 3), ("method", "check", "Other", 8)],
        "trigger/Trg.trg": [("function", '"TRG"', None, 1), ("type", "curX", None, 4)],
        "testcases/plsql/UT_PKG.pkb": [("class", "UT_PKG", None, 1)],
    }, [
        ("plsql/Other.pkb::Other.Start", "plsql/Pkg.pks::Pkg.Log", "CALLS", 1.0),
        ("plsql/Other.pkb::Other.Start", "plsql/Pkg.pkb::Pkg.Log", "CALLS", 1.0),
        ("plsql/Pkg.pkb::Pkg.Log", "plsql/Other.pkb::Other.Start", "CALLS", 0.5),
        ("plsql/Pkg.pkb::Pkg.run", "plsql/Pkg.pkb::run.check", "CALLS", 1.0),
        ("plsql/Pkg.pkb::Pkg.run", "plsql/Pkg.pkb::Pkg.check", "CALLS", 1.0),
        ("plsql/Other.pkb::Other.Start", "?::pkg.RUN", "CALLS", 1.0),
        ("plsql/Other.pkb::Other.Start", "?::CHECK", "CALLS", 1.0),
        ("plsql/Other.pkb::Other.Start", "?::NVL", "CALLS", 1.0),
        ("plsql/Pkg.pkb::Pkg.run", "?::nvl", "CALLS", 1.0),
        ('trigger/Trg.trg::"TRG"', "?::Nvl", "CALLS", 1.0),
    ])
    return root


class TestPlsql:
    def test_specification_and_body_become_one_node(self, plsql):
        graph = export(plsql)
        assert graph.places(graph.node("Pkg")) == [("plsql/Pkg.pkb", 1), ("plsql/Pkg.pks", 1)]
        assert graph.kind(graph.node("Pkg")) == "package"

    def test_names_are_matched_case_insensitively(self, plsql):
        graph = export(plsql)
        assert graph.places(graph.node("run")) == [("plsql/Pkg.pkb", 20), ("plsql/Pkg.pks", 5)]

    def test_nested_routine_belongs_to_the_enclosing_one(self, plsql):
        graph = export(plsql)
        checks = {graph.places(i)[0]: graph.parent(i) for i, name in enumerate(graph.names) if name == "check"}
        assert checks == {("plsql/Pkg.pkb", 22): "run", ("plsql/Pkg.pkb", 60): "Pkg", ("plsql/Other.pkb", 8): "Other"}

    def test_trigger_holds_its_declarations(self, plsql):
        graph = export(plsql)
        trigger = graph.node("TRG")
        assert graph.kind(trigger) == "trigger"
        assert graph.parent(trigger) is None
        assert graph.parent(graph.node("curX")) == "TRG"

    def test_tests_are_flagged(self, plsql):
        graph = export(plsql)
        assert graph.flags(graph.node("UT_PKG")) & html.FLAG_TEST
        assert not graph.flags(graph.node("Pkg")) & html.FLAG_TEST


class TestCalls:
    def test_all_targets(self, plsql):
        graph = export(plsql)
        own_check = {i for i, name in enumerate(graph.names) if name == "check" and graph.parent(i) == "Other"}
        assert graph.calls(graph.node("Start")) == {graph.node("Log"), graph.node("run"), graph.node("NVL", "external")} | own_check

    def test_symbols_of_one_name_are_told_apart(self, plsql):
        graph = export(plsql)
        checks = {i for i, name in enumerate(graph.names) if name == "check" and graph.places(i)[0][0] == "plsql/Pkg.pkb"}
        assert len(checks) == 2
        assert checks < graph.calls(graph.node("run"))

    def test_plsql_is_not_linked_by_the_name_only(self, plsql):
        graph = export(plsql)
        assert graph.calls(graph.node("Log")) == set()

    def test_calls_to_two_packages_are_two_calls(self, tmp_path):
        write_graph(tmp_path, {f"{p}.pkb": [("class", p, None, 1), ("method", "flush", p, 2)] for p in ("A", "B", "C")}, [
            ("C.pkb::C.flush", "A.pkb::A.flush", "CALLS", 1.0), ("C.pkb::C.flush", "B.pkb::B.flush", "CALLS", 1.0),
        ])
        graph = export(tmp_path)
        a, b, c = (i for i, name in enumerate(graph.names) if name == "flush")
        assert graph.calls(c) == {a, b}

    def test_other_unresolved_calls_share_an_external_node(self, plsql):
        graph = export(plsql)
        external = graph.node("NVL", "external")
        assert graph.flags(external) == html.FLAG_EXTERNAL
        assert graph.places(external) == []
        assert external in graph.calls(graph.node("Start")) & graph.calls(graph.node("run")) & graph.calls(graph.node("TRG"))

    def test_unresolved_call_is_linked_to_another_repo(self, plsql, tmp_path):
        customer = tmp_path / "customer-db"
        customer.mkdir()
        write_graph(customer, {"plsql/Cust.pkb": [("class", "Cust", None, 1), ("method", "go", "Cust", 2)]}, [("plsql/Cust.pkb::Cust.go", "?::pkg.log", "CALLS", 1.0)])
        alone, both = export(customer), export(customer, plsql)
        assert alone.calls(alone.node("go")) == {alone.node("pkg.log", "external")}
        assert both.calls(both.node("go")) == {both.node("Log")}

    def test_call_without_prefix_reaches_only_what_stands_alone_in_another_repo(self, plsql, tmp_path):
        customer, core = tmp_path / "customer-db", tmp_path / "core-db"
        customer.mkdir()
        core.mkdir()
        write_graph(customer, {"plsql/Cust.pkb": [("class", "Cust", None, 1), ("method", "go", "Cust", 2)]}, [
            ("plsql/Cust.pkb::Cust.go", f"?::{name}", "CALLS", 1.0) for name in ("log", "trg", "ORDER_LINE", "round_up", "utl.round_up")
        ])
        write_graph(core, {"Order_Line.tps": [("class", "Order_Line", None, 1)], "round_up.fct": [("function", "Round_Up", None, 1)]})
        graph = export(customer, plsql, core)
        outside = {graph.node(name, "external") for name in ("log", "trg", "utl.round_up")}
        assert graph.calls(graph.node("go")) == {graph.node("Order_Line"), graph.node("Round_Up")} | outside

    def test_method_of_an_object_from_another_repo_is_not_linked(self, tmp_path):
        customer, core = tmp_path / "customer-db", tmp_path / "core-db"
        customer.mkdir()
        core.mkdir()
        write_graph(customer, {"Cust.pkb": [("class", "Cust", None, 1), ("method", "go", "Cust", 2), ("method", "getSid", "Cust", 9)]}, [("Cust.pkb::Cust.go", "?::getSid", "CALLS", 0.5)])
        write_graph(core, {"Shipment.tpb": [("class", "Shipment", None, 1), ("method", "getSid", "Shipment", 2)]})
        graph = export(customer, core)
        assert graph.calls(graph.node("go")) == {graph.node("getSid", "external")}

    def test_languages_are_not_linked_with_each_other(self, plsql, tmp_path):
        customer, app = tmp_path / "customer-db", tmp_path / "app"
        customer.mkdir()
        app.mkdir()
        write_graph(customer, {"Cust.pkb": [("class", "Cust", None, 1), ("method", "go", "Cust", 2)]}, [("Cust.pkb::Cust.go", "?::tool.stop", "CALLS", 1.0)])
        write_graph(app, {"tool.py": [("class", "tool", None, 1), ("method", "stop", "tool", 2)]}, [("tool.py::tool.stop", "?::pkg.log", "CALLS", 1.0)])
        graph = export(customer, app, plsql)
        assert graph.calls(graph.node("go")) == {graph.node("tool.stop", "external")}
        assert graph.calls(graph.node("stop")) == {graph.node("pkg.log", "external")}


class TestOtherLanguages:
    @pytest.fixture
    def graph(self, tmp_path):
        (tmp_path / "calc.py").write_text("class Calculator:\n    def add(self, a, b):\n        return a + b\n\ndef helper():\n    return Calculator().add(1, 2)\n")
        (tmp_path / "main.py").write_text("from calc import helper\n\ndef main():\n    helper()\n")
        (tmp_path / "empty.py").write_text("import os\n")
        store = GraphStore(str(tmp_path))
        store.open()
        GraphBuilder(str(tmp_path), store).build()
        store.close()
        return export(tmp_path)

    def test_file_holds_several_top_level_symbols(self, graph):
        assert graph.kind(graph.node("calc.py")) == "file"
        assert graph.parent(graph.node("Calculator")) == "calc.py"
        assert graph.parent(graph.node("helper")) == "calc.py"

    def test_single_symbol_stands_for_its_file(self, graph):
        assert "main.py" not in graph.names
        assert graph.parent(graph.node("main")) is None
        assert graph.flags(graph.node("main")) & html.FLAG_ENTRY

    def test_file_without_symbols_is_kept(self, graph):
        assert graph.kind(graph.node("empty.py")) == "file"

    def test_imports_connect_files(self, graph):
        assert graph.calls(graph.node("main"), "IMPORTS") == {graph.node("calc.py")}

    def test_name_counts_if_a_single_symbol_has_it(self, tmp_path):
        write_graph(tmp_path, {
            "app.py": [("function", "go", None, 1)],
            "store.py": [("class", "Store", None, 1), ("method", "save", "Store", 2), ("method", "close", "Store", 5)],
            "file.py": [("class", "File", None, 1), ("method", "close", "File", 2)],
        }, [("app.py::go", target, "CALLS", 0.5) for target in ("store.py::Store.save", "store.py::Store.close", "file.py::File.close")])
        graph = export(tmp_path)
        assert graph.calls(graph.node("go")) == {graph.node("save")}


def test_unknown_kinds_and_relations_are_exported(tmp_path):
    write_graph(tmp_path, {"a.xy": [("widget", "A", None, 1)], "b.xy": [("widget", "B", None, 1)]}, [("a.xy::A", "b.xy::B", "EMITS", 0.7)])
    graph = export(tmp_path)
    assert graph.calls(graph.node("A"), "EMITS") == {graph.node("B")}
    assert graph.data["kinds"][0] == {"id": "widget", "label": "Widget", "icon": "code"}


class TestOutput:
    def test_viewer_is_copied_unchanged_next_to_the_data(self, plsql, tmp_path):
        out = tmp_path / "out" / "all.html"
        out.parent.mkdir()
        html.main([str(plsql), "-o", str(out)])
        assert out.read_bytes() == html.VIEWER.read_bytes()
        assert sorted(p.name for p in out.parent.iterdir()) == ["all.html", "all.json", "all.json.js"]

    def test_script_twin_holds_the_same_json(self, plsql, tmp_path):
        out = tmp_path / "all.html"
        html.main([str(plsql), "-o", str(out)])
        packed = re.fullmatch(r'codetreeGraph\("([A-Za-z0-9+/=]+)"\);\n', (tmp_path / "all.json.js").read_text())
        assert json.loads(gzip.decompress(base64.b64decode(packed[1]))) == json.loads((tmp_path / "all.json").read_text(encoding="utf-8"))

    def test_exclude_leaves_out_files(self, plsql, tmp_path):
        html.main([str(plsql), "-o", str(tmp_path / "all.html"), "--exclude", "other"])
        names = json.loads((tmp_path / "all.json").read_text(encoding="utf-8"))["nodes"]["name"]
        assert "Pkg" in names and not any("Other" in name for name in names)

    def test_unfinished_index_never_replaces_an_export(self, plsql, tmp_path, capsys):
        out = tmp_path / "all.html"
        html.main([str(plsql), "-o", str(out)])
        assert "still indexing" not in capsys.readouterr().out
        before = (tmp_path / "all.json").read_bytes()
        rebuilding = tmp_path / "rebuilding"
        rebuilding.mkdir()
        store = GraphStore(str(rebuilding))
        store.open()
        store.close()
        with pytest.raises(SystemExit):
            html.main([str(rebuilding), "-o", str(out)])
        assert "still indexing rebuilding" in capsys.readouterr().out
        assert (tmp_path / "all.json").read_bytes() == before

    def test_graph_of_an_older_codetree_is_reported(self, plsql, tmp_path, capsys):
        html.main([str(plsql), "-o", str(tmp_path / "all.html")])
        assert "older codetree" not in capsys.readouterr().out
        with sqlite3.connect(plsql / ".codetree" / "graph.db") as conn:
            conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
        html.main([str(plsql), "-o", str(tmp_path / "all.html")])
        assert "all-db was indexed by an older codetree" in capsys.readouterr().out

    def test_parent_folder_finds_all_repos(self, plsql, tmp_path):
        assert [name for name, _ in html.find_dbs([str(tmp_path)])] == ["all-db"]

    def test_viewer_needs_no_network(self):
        page = html.VIEWER.read_text(encoding="utf-8")
        assert not re.search(r"""(src|href)=["'](https?:)?//|@import|url\(["']?https?:""", page)
