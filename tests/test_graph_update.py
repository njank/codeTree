"""After any edit the updated graph equals one that is built from scratch."""

import itertools
import json
import os
import random
import re
import sqlite3
from contextlib import closing
from typing import NamedTuple

import pytest

from codetree.graph.builder import GraphBuilder
from codetree.graph.store import GraphStore
from codetree.index_state import IndexState
from codetree.languages.python import PythonPlugin


class Sample(NamedTuple):
    files: dict[str, str]
    caller: str
    calls: dict[str, float]  # of the caller, with their weight


PYTHON = Sample(
    {
        "money.py": "def add(a, b):\n    return a + b\n",
        "shop/money.py": "def subtract(a, b):\n    return a - b\n",
        "prices.py": 'import money\n\ndef total(order):\n    """Sum."""\n    return money.add(order, tax(order))\n\ndef tax(order):\n    return 1\n',
        "orders.py": "from prices import total\n\nclass Order:\n    def save(self):\n        return total(self) + flush()\n",
        "main.py": "from orders import Order\nfrom prices import total\n\ndef main():\n    Order().save()\n    total(1)\n    audit()\n",
        "test_prices.py": "from prices import total\n\ndef test_total():\n    assert total(1)\n",
    },
    "main.py::main",
    {"orders.py::Order": 1.0, "orders.py::Order.save": 1.0, "prices.py::total": 1.0, "?::audit": 0.5},
)
GO = Sample(
    {
        "orders.go": "package main\n\ntype Order struct{}\n\ntype Draft struct{}\n\nfunc (x Order) Save() {}\n",
        "main.go": "package main\n\nfunc main() {\n\tx.Save()\n}\n",
    },
    "main.go::main",
    {"orders.go::Order.Save": 0.5},
)
PLSQL = Sample(
    {
        "Document.tps": "create or replace type Document as object (sid number, member function getSid return number) not final;\n/\n",
        "Invoice.tps": "create or replace type Invoice under Document (lines LineList, member function getLines return LineList);\n/\n",
        "Invoice.tpb": "create or replace type body Invoice is\nmember function getLines return LineList is\nbegin\nreturn lines;\nend;\nend;\n/\n",
        "Line.tps": "create or replace type Line as object (amount number, member procedure save);\n/\n",
        "Article.tps": "create or replace type Article as object (amount number, member procedure save, member procedure ship);\n/\n",
        "LineList.tps": "create or replace type LineList as table of Line;\n/\n",
        "orders.pkb": "create or replace package body Orders is\nfunction getInvoice(p number) return Invoice is\nbegin\nreturn null;\nend getInvoice;\nfunction total return number is\nbegin\nreturn getInvoice(1).getSid();\nend total;\nend Orders;\n/\n",
        "report.pkb": "create or replace package REPORT is\nprocedure RUN;\nend;\n/\ncreate or replace package body Report is\nprocedure run is\nv Invoice;\nbegin\nv.getSid();\norders.getInvoice(2).getLines()(1).save();\naudit(orders.total);\nend run;\nend Report;\n/\n",
    },
    "report.pkb::REPORT.RUN",
    dict.fromkeys(("orders.pkb::Orders.total", "orders.pkb::Orders.getInvoice", "Document.tps::Document.getSid", "Invoice.tps::Invoice.getLines", "Invoice.tpb::Invoice.getLines", "Line.tps::Line.save", "?::audit"), 1.0),
)

COLUMNS = {
    "files": "file_path, sha256, language, is_test",
    "symbols": "qualified_name, name, kind, parent_qn, file_path, start_line, end_line, doc, params, is_test, is_entry_point",
    "edges": "source_qn, target_qn, type, weight",
    "raw_links": "file_path, interface, links",
}
_ticks = itertools.count(1_700_000_000)


class Repo:
    def __init__(self, path, files):
        self.path = path
        path.mkdir()
        for name, text in files.items():
            self.write(name, text)

    def write(self, name, text):
        file = self.path / name
        file.parent.mkdir(exist_ok=True)
        file.write_text(text)
        tick = next(_ticks)
        os.utime(file, (tick, tick))  # two edits within one tick of the clock would look like none

    def files(self):
        return {file.relative_to(self.path).as_posix(): file.read_text() for file in sorted(self.path.rglob("*")) if file.is_file() and ".codetree" not in file.parts}

    def start(self):
        """Start the server once."""
        state = IndexState(str(self.path))
        try:
            state.build(raise_errors=True)
        finally:
            state.close()

    def query(self, sql, *parameters):
        with closing(sqlite3.connect(self.path / ".codetree" / "graph.db")) as connection, connection:
            return connection.execute(sql, parameters).fetchall()

    def graph(self):
        return {table: set(self.query(f"SELECT {columns} FROM {table}")) for table, columns in COLUMNS.items()}

    def loose_calls(self):
        """Calls that start or end at a symbol the graph does not have."""
        symbols = "(SELECT qualified_name FROM symbols)"
        return self.query(f"SELECT * FROM edges WHERE type = 'CALLS' AND (source_qn NOT IN {symbols} OR target_qn NOT LIKE '?::%' AND target_qn NOT IN {symbols})")

    def calls(self, caller):
        return dict(self.query("SELECT target_qn, weight FROM edges WHERE type = 'CALLS' AND source_qn = ?", caller))


@pytest.fixture
def new_repo(tmp_path):
    numbers = itertools.count()

    def create(files):
        if any(name.endswith(".tps") for name in files):
            pytest.importorskip("tree_sitter_plsql")
        return Repo(tmp_path / str(next(numbers)), files)

    return create


def changed(sample, *names, **others):
    """Expected calls: those of the sample without some names, with others."""
    return {name: weight for name, weight in sample.calls.items() if name not in names} | others


EDITS = {
    "comment": (PYTHON, {"prices.py": ("def total", "# note\ndef total")}, PYTHON.calls),
    "documentation and parameters": (PYTHON, {"prices.py": ('order):\n    """Sum."""', 'order, date):\n    """Total."""')}, PYTHON.calls),
    "routine renamed": (PYTHON, {"prices.py": ("def total", "def amount")}, changed(PYTHON, "prices.py::total", **{"?::total": 0.5})),
    "routine added": (PYTHON, {"money.py": ("def add", "def audit():\n    pass\n\ndef add")}, changed(PYTHON, "?::audit", **{"money.py::audit": 0.5})),
    "import removed": (PYTHON, {"main.py": ("from prices import total\n", "")}, changed(PYTHON, **{"prices.py::total": 0.5})),
    "file removed": (PYTHON, {"prices.py": None}, changed(PYTHON, "prices.py::total", **{"?::total": 0.5})),
    "file added": (PYTHON, {"audit.py": "def audit():\n    pass\n"}, changed(PYTHON, "?::audit", **{"audit.py::audit": 0.5})),
    "file moved": (PYTHON, {"orders.py": None, "shop/orders.py": PYTHON.files["orders.py"]}, changed(PYTHON, "orders.py::Order", "orders.py::Order.save", **{"shop/orders.py::Order": 1.0, "shop/orders.py::Order.save": 1.0})),
    "method of another type": (GO, {"orders.go": ("(x Order)", "(x Draft)")}, {"orders.go::Draft.Save": 0.5}),
    "PL/SQL comment": (PLSQL, {"orders.pkb": ("function total", "-- note\nfunction total")}, PLSQL.calls),
    "PL/SQL parameters": (PLSQL, {"orders.pkb": ("(p number)", "(p number, q date)")}, PLSQL.calls),
    "PL/SQL routine renamed": (PLSQL, {"orders.pkb": ("function total", "function amount")}, changed(PLSQL, "orders.pkb::Orders.total")),
    "PL/SQL routine becomes a cursor": (PLSQL, {"orders.pkb": ("function total return number is\nbegin\nreturn getInvoice(1).getSid();\nend total;", "cursor total is select 1 from dual;")}, changed(PLSQL, "orders.pkb::Orders.total")),
    "PL/SQL list element": (PLSQL, {"LineList.tps": ("of Line", "of Article")}, changed(PLSQL, "Line.tps::Line.save", **{"Article.tps::Article.save": 1.0})),
    "PL/SQL return type": (PLSQL, {"orders.pkb": ("return Invoice", "return Article")}, changed(PLSQL, "Invoice.tps::Invoice.getLines", "Invoice.tpb::Invoice.getLines", "Line.tps::Line.save")),
    "PL/SQL supertype": (PLSQL, {"Invoice.tps": ("under Document", "under Depot")}, changed(PLSQL, "Document.tps::Document.getSid", **{"?::Depot.getSid": 1.0})),
    "PL/SQL file removed": (PLSQL, {"Line.tps": None}, changed(PLSQL, "Line.tps::Line.save", **{"?::Line.save": 1.0})),
    "PL/SQL file added": (PLSQL, {"audit.prc": "create or replace procedure Audit(p number) is\nbegin\nnull;\nend;\n/\n"}, changed(PLSQL, "?::audit", **{"audit.prc::Audit": 1.0})),
}


@pytest.mark.parametrize("sample, edits, expected", EDITS.values(), ids=EDITS)
def test_edit(new_repo, sample, edits, expected):
    repo = new_repo(sample.files)
    repo.start()
    assert repo.calls(sample.caller) == sample.calls
    for name, edit in edits.items():
        if edit is None:
            (repo.path / name).unlink()
        elif isinstance(edit, str):
            repo.write(name, edit)
        else:
            assert sample.files[name].count(edit[0]) == 1
            repo.write(name, sample.files[name].replace(*edit))
    repo.start()
    assert repo.calls(sample.caller) == expected
    rebuilt = new_repo(repo.files())
    rebuilt.start()
    assert repo.graph() == rebuilt.graph()
    assert repo.loose_calls() == []


def random_edit(rng, repo, originals):
    files = repo.files()
    name = rng.choice(sorted(files or originals))
    text = files.get(name, "")
    names = sorted(set(re.findall(r"\w+", " ".join(originals.values()))))
    match rng.choice(("rename", "rename", "insert", "delete", "restore", "copy", "swap", "cut", "touch")):
        case "rename" if words := list(re.finditer(r"\w+", text)):
            word = rng.choice(words)
            repo.write(name, text[:word.start()] + rng.choice(names) + text[word.end():])
        case "insert":
            lines = text.splitlines(keepends=True)
            lines.insert(rng.randrange(len(lines) + 1), rng.choice("".join(originals.values()).splitlines(keepends=True)))
            repo.write(name, "".join(lines))
        case "delete" if len(files) > 1:
            (repo.path / name).unlink()
        case "restore":
            name = rng.choice(sorted(originals))
            repo.write(name, originals[name])
        case "copy":
            repo.write(f"copy{rng.randrange(3)}_{os.path.basename(name)}", text)
        case "swap" if files:
            other = rng.choice(sorted(files))
            repo.write(name, files[other])
            repo.write(other, text)
        case "cut":
            repo.write(name, text[:rng.randrange(len(text) + 1)])
        case _ if name in files:
            repo.write(name, text)


@pytest.mark.parametrize("sample", [PYTHON, PLSQL], ids=["python", "plsql"])
@pytest.mark.parametrize("seed", range(2))
def test_random_edits(new_repo, sample, seed):
    rng = random.Random(seed)
    repo = new_repo(sample.files)
    repo.start()
    for _ in range(20):
        for _ in range(rng.choice((1, 1, 2, 4))):
            random_edit(rng, repo, sample.files)
        repo.start()
        rebuilt = new_repo(repo.files())
        rebuilt.start()
        assert repo.graph() == rebuilt.graph()
        assert repo.loose_calls() == []


def test_unchanged_files_are_not_read_for_new_links(new_repo, monkeypatch):
    repo = new_repo(PYTHON.files)
    repo.start()
    read, extract = [], GraphBuilder._extract_raw_links
    monkeypatch.setattr(GraphBuilder, "_extract_raw_links", lambda builder, entry: read.append(entry.path.name) or extract(builder, entry))
    repo.write("money.py", "def audit():\n    pass\n")
    repo.start()
    assert repo.calls("main.py::main")["money.py::audit"] == 0.5
    assert read == ["money.py"]


def test_graph_that_is_older_than_the_index(new_repo):
    repo = new_repo(PYTHON.files)
    repo.start()
    graph = repo.graph()
    (repo.path / ".codetree" / "graph.db").unlink()
    repo.start()
    assert repo.graph() == graph


def test_other_files_are_only_linked_again_if_the_interface_changes(new_repo, monkeypatch):
    repo = new_repo(PYTHON.files)
    repo.start()
    monkeypatch.setattr(GraphStore, "raw_links", lambda store: pytest.fail("links of all files read"))
    repo.start()
    edited = "# note\n" + PYTHON.files["prices.py"].replace("total(order)", "total(order, date)").replace("Sum", "Total").replace("tax(order))", "tax(order), audit())")
    repo.write("prices.py", edited)
    repo.start()
    assert repo.calls("prices.py::total") == {"money.py::add": 1.0, "prices.py::tax": 1.0, "?::audit": 0.5}
    repo.write("prices.py", edited + "\ndef new():\n    pass\n")
    with pytest.raises(pytest.fail.Exception):
        repo.start()


def test_file_without_raw_links_counts_as_changed(new_repo):
    repo = new_repo(PYTHON.files)
    repo.start()
    graph = repo.graph()
    repo.query("DELETE FROM raw_links WHERE file_path = 'main.py'")
    repo.start()
    assert repo.graph() == graph


def test_builder_can_build_again(new_repo):
    repo = new_repo(PYTHON.files)
    with closing(GraphStore(str(repo.path))) as store:
        store.open()
        builder = GraphBuilder(str(repo.path), store)
        builder.build()
        repo.write("audit.py", "def audit():\n    pass\n")
        builder.build()
    assert repo.calls("main.py::main") == EDITS["file added"][2]


def test_links_other_than_calls(new_repo):
    repo = new_repo(PYTHON.files)
    repo.start()
    links = repo.query("SELECT type, source_qn, target_qn FROM edges WHERE type != 'CALLS'")
    assert sorted(links) == [
        ("CONTAINS", "orders.py::Order", "orders.py::Order.save"),
        ("IMPORTS", "main.py::__file__", "orders.py::__file__"),
        ("IMPORTS", "main.py::__file__", "prices.py::__file__"),
        ("IMPORTS", "orders.py::__file__", "prices.py::__file__"),
        ("IMPORTS", "prices.py::__file__", "money.py::__file__"),
        ("IMPORTS", "test_prices.py::__file__", "prices.py::__file__"),
        ("TESTS", "test_prices.py::test_total", "prices.py::total"),
    ]


def test_all_files_removed(new_repo):
    repo = new_repo(PYTHON.files)
    repo.start()
    for name in PYTHON.files:
        (repo.path / name).unlink()
    repo.start()
    assert not any(repo.graph().values())


def test_raw_links(new_repo, monkeypatch):
    repo = new_repo({
        "a.py": "import os.path\nfrom shop.prices import total as t\n\ndef run():\n    t(1)\n\nclass Order:\n    def save(self):\n        run()\n        self.run()\n",
        "b.ts": "import { add } from './lib/math';\nfunction run() { add(1); }\n",
        "c.c": '#include <stdio.h>\n#include "lib/math.h"\n',
    })

    def raw_links():
        repo.start()
        return {name: json.loads(links) for name, links in repo.query("SELECT file_path, links FROM raw_links")}

    links = raw_links()
    assert links["a.py"] == {
        "calls": {"::run": ["t"], "::Order.save": ["run"]},
        "modules": ["os.path", "shop.prices"],
        "imported": ["os", "os.path", "shop", "shop.prices", "t", "total"],
    }
    assert links["b.ts"]["calls"] == {"::run": ["add"]}
    assert {"add", "math", "lib"} <= set(links["b.ts"]["imported"])
    assert links["c.c"] == {"calls": {}, "modules": [], "imported": ["lib", "lib/math.h", "math", "math.h", "stdio", "stdio.h"]}
    monkeypatch.setattr(PythonPlugin, "extract_imports", lambda plugin, source: [{"line": 1, "text": "import"}])
    repo.write("a.py", "import\n")
    assert raw_links()["a.py"] == {"calls": {}, "modules": [], "imported": []}
