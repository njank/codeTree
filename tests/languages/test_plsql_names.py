"""PL/SQL ignores the case of names, so every lookup has to; quotes around a name are not part of it."""

import pytest

pytest.importorskip("tree_sitter_plsql")

from codetree.graph.builder import GraphBuilder
from codetree.graph.queries import GraphQueries
from codetree.graph.store import GraphStore
from codetree.indexer import Indexer
from codetree.languages.plsql import PlsqlPlugin
from codetree.server import create_server

ORDERS = """create or replace package body Orders is
procedure GetRow(p number) is
begin
  if p > 1 then null; end if;
end;
procedure getRow(p varchar2) is
begin
  null;
end;
procedure Book is
begin
  GETROW(1);
  getrow(2);
end;
end;
/
"""
FILES = {
    "Orders.pkb": ORDERS,
    "Quota.pkb": "create or replace package body Quota is\nprocedure run is\nbegin\n  ORDERS.getrow(1);\nend;\nend;\n/\n",
    "lock.trg": 'create or replace trigger "ORDERS_LOCK" before insert on t for each row\nbegin\n  "Orders"."Book";\nend;\n/\n',
    "test_quota.pkb": "create or replace package body test_quota is\nprocedure test_getrow is\nbegin\n  orders.GETROW(1);\nend;\nend;\n/\n",
    "App.java": "class App {\n  void getRow() {}\n  void go() { getRow(); }\n}\n",
    "AppTest.java": "class AppTest {\n  void check() { new App().go(); }\n}\n",
}
SPELLINGS = ["GetRow", "GETROW", "getrow", '"GetRow"']


@pytest.fixture
def repo(tmp_path):
    for path, text in FILES.items():
        (tmp_path / path).write_text(text)
    return tmp_path


@pytest.fixture
def indexer(repo):
    indexer = Indexer(repo)
    indexer.build()
    return indexer


@pytest.fixture
def queries(repo, indexer):
    store = GraphStore(str(repo))
    store.open()
    GraphBuilder(str(repo), store).build(indexer)
    yield GraphQueries(store)
    store.close()


def affected(queries, name):
    return {entry["qualified_name"] for entries in queries.change_impact(symbol_query=name)["impact"].values() for entry in entries}


@pytest.mark.parametrize("name", SPELLINGS)
class TestAnySpelling:
    def test_source(self, indexer, name):
        assert indexer.get_symbol("Orders.pkb", name)[1] == 2

    def test_references(self, indexer, name):
        found = [ref["file"] for ref in indexer.find_references(name)]
        assert found.count("Orders.pkb") == 4 and "Quota.pkb" in found and "test_quota.pkb" in found

    def test_callers(self, indexer, name):
        assert {"file": "Quota.pkb", "line": 4} in indexer.get_call_graph("Orders.pkb", name)["callers"]

    def test_blast_radius(self, indexer, name):
        callers = [caller["name"] for caller in indexer.get_blast_radius("Orders.pkb", name)["callers"]]
        # Java calls are matched by the bare name, so go() can mean this getRow too.
        assert sorted(callers) == ["Book", "ORDERS_LOCK", "check", "go", "run", "test_getrow"]

    def test_change_impact(self, queries, name):
        assert affected(queries, name) == {"Orders.pkb::Orders.Book", "Quota.pkb::Quota.run", "lock.trg::ORDERS_LOCK"}

    def test_tests(self, indexer, name):
        assert "test_getrow" in {test["name"] for test in indexer.find_tests("Orders.pkb", name)}

    def test_search(self, indexer, queries, name):
        assert "Orders.pkb" in {hit["file"] for hit in indexer.search_symbols(query=name)}
        assert "Orders.pkb::Orders.GetRow" in {hit["qualified_name"] for hit in queries.search_graph(query=name)["results"]}
        assert "Orders.pkb::Orders.GetRow" in {hit.qualified_name for hit in queries.resolve_symbol(name)}

    def test_doc_suggestions(self, indexer, queries, name):
        assert {hit["qualified_name"] for hit in queries.suggest_docs(indexer, file_path="Orders.pkb", symbol_name=name)} == {"Orders.pkb::Orders.GetRow"}


def test_overloads_in_two_spellings_are_one_symbol(indexer, queries):
    hits = queries.search_graph(query="getrow", file_pattern="Orders.pkb")["results"]
    assert [(hit["qualified_name"], hit["name"]) for hit in hits] == [("Orders.pkb::Orders.GetRow", "GetRow")]
    assert [call["name"] for call in indexer.get_blast_radius("Quota.pkb", "run")["calls"]] == ["GetRow"]


def test_routines_inside_overloads_in_two_spellings(tmp_path):
    (tmp_path / "batch.pkb").write_text("""create or replace package body Batch is
procedure first is begin null; end;
procedure second is begin null; end;
procedure Outer is
  procedure helper is begin FIRST; end;
begin
  HELPER;
end;
procedure OUTER(p number) is
  procedure Helper is begin SECOND; end;
begin
  helper;
end;
end;
/
""")
    indexer = Indexer(tmp_path)
    indexer.build()
    store = GraphStore(str(tmp_path))
    store.open()
    GraphBuilder(str(tmp_path), store).build(indexer)
    [helper] = store.symbols_by_name("helper")
    callees = [edge.target_qn for edge in store.edges_from("batch.pkb::Outer.helper", "CALLS")]
    outer = {edge.target_qn for edge in store.edges_from("batch.pkb::Batch.Outer", "CALLS")}
    store.close()
    assert (helper.qualified_name, helper.parent_qn) == ("batch.pkb::Outer.helper", "batch.pkb::Outer")
    assert sorted(callees) == ["batch.pkb::Batch.first", "batch.pkb::Batch.second"]
    assert outer == {"batch.pkb::Outer.helper", *callees}
    assert sorted(caller["name"] for caller in indexer.get_blast_radius("batch.pkb", "first")["callers"]) == ["Outer", "helper"]
    assert {call["name"] for call in indexer.get_blast_radius("batch.pkb", "helper")["calls"]} == {"first", "second"}


def test_skeleton_keeps_every_spelling(indexer):
    assert [item["name"] for item in indexer.get_skeleton("Orders.pkb")] == ["Orders", "GetRow", "getRow", "Book"]


def test_calls_are_listed_once_in_the_most_readable_spelling():
    body = b"create or replace package body a is\nprocedure run is\nbegin\n  GETROW(1);\n  getRow(1);\n  getrow(1);\nend;\nend;\n/\n"
    assert PlsqlPlugin().extract_calls_in_function(body, "RUN") == ["getRow"]


def test_quotes_are_not_part_of_a_name(indexer):
    assert [item["name"] for item in indexer.get_skeleton("lock.trg")] == ["ORDERS_LOCK"]
    assert indexer.get_symbol("lock.trg", "orders_lock") == indexer.get_symbol("lock.trg", '"ORDERS_LOCK"') != None
    assert indexer.get_call_graph("lock.trg", "orders_lock")["calls"] == ["Book"]
    assert "lock.trg" in {ref["file"] for ref in indexer.find_references("book")}


def test_quoted_package_and_type(tmp_path):
    (tmp_path / "a.pkb").write_text('create or replace package body "Quota" is\nprocedure run is\n  v "Shipment";\nbegin\n  v."GetSid"();\nend;\nend;\n/\n')
    indexer = Indexer(tmp_path)
    indexer.build()
    store = GraphStore(str(tmp_path))
    store.open()
    GraphBuilder(str(tmp_path), store).build(indexer)
    edges = store.edges_from("a.pkb::Quota.run", "CALLS")
    store.close()
    assert indexer.get_skeleton("a.pkb")[1]["parent"] == "Quota"
    assert [edge.target_qn for edge in edges] == ["?::Shipment.GetSid"]


def test_dead_code_with_a_quoted_name_next_to_another_language(indexer):
    assert "ORDERS_LOCK" in {item["name"] for item in indexer.find_dead_code()}


def test_test_routine_is_linked_to_what_it_tests(queries):
    edges = queries._store.edges_to("Orders.pkb::Orders.GetRow", edge_type="TESTS")
    assert [edge.source_qn for edge in edges] == ["test_quota.pkb::test_quota.test_getrow"]


def test_call_from_before_the_package_existed(tmp_path):
    (tmp_path / "Quota.pkb").write_text(FILES["Quota.pkb"])
    store = GraphStore(str(tmp_path))
    store.open()
    GraphBuilder(str(tmp_path), store).build()
    (tmp_path / "Orders.pkb").write_text(ORDERS)
    GraphBuilder(str(tmp_path), store).build()
    assert "Quota.pkb::Quota.run" in affected(GraphQueries(store), "GetRow")
    store.close()


def test_other_languages_stay_case_sensitive(indexer, queries):
    assert [caller["name"] for caller in indexer.get_blast_radius("App.java", "getRow")["callers"]] == ["go", "check"]
    assert indexer.get_blast_radius("App.java", "getrow")["callers"] == []
    assert "App.java" not in {ref["file"] for ref in indexer.find_references("GETROW")}
    assert {symbol.file_path for symbol in queries._store.symbols_by_name("getrow")} == {"Orders.pkb"}
    assert {symbol.file_path for symbol in queries._store.symbols_by_name("getRow")} == {"Orders.pkb", "App.java"}


def test_python_names_differ_by_case(tmp_path):
    (tmp_path / "test_lib.py").write_text("def test_save():\n    save()\n\ndef call():\n    save()\n")
    store = GraphStore(str(tmp_path))
    store.open()
    GraphBuilder(str(tmp_path), store).build()
    (tmp_path / "lib.py").write_text("def Save():\n    pass\n")
    (tmp_path / "test_other.py").write_text("def test_save():\n    pass\n")
    GraphBuilder(str(tmp_path), store).build()
    queries = GraphQueries(store)
    assert queries.change_impact(symbol_query="Save") == {
        "changed_symbols": [{"qualified_name": "lib.py::Save", "name": "Save", "file": "lib.py"}], "impact": {}, "affected_tests": [],
    }
    store.close()


def test_names_with_special_characters():
    body = b"create or replace package body a is\nprocedure sys$run# is begin null; end;\nprocedure go is begin SYS$RUN#; end;\nend;\n/\n"
    assert [usage["line"] for usage in PlsqlPlugin().extract_symbol_usages(body, "sys$run#")] == [2, 3]


def test_clones_ignore_the_case_of_keywords():
    normalize = PlsqlPlugin().normalize_source_for_clones
    assert normalize(b"procedure a is\nbegin\n  null;\nend;") == normalize(b"PROCEDURE b IS\nBEGIN\n  NULL;\nEND;")
