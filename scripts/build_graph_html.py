#!/usr/bin/env python3
"""Export codetree graphs as JSON and put the code graph viewer next to it.

Reads the SQLite graph that codetree maintains at <repo>/.codetree/graph.db and writes it to one JSON file: files, symbols, parameters, docs, all edge types, tests and unresolved calls. What to show is decided in the viewer, not here. No dependencies beyond the stdlib.

The viewer (scripts/code-graph.html) is static. It is copied, never generated or changed: names, icons and colours of symbol kinds, relations, flags and extra columns come from the JSON (see to_json), so a new language or edge type needs a change in this script only.

A source is a repo root, a graph.db path, or a parent folder (e.g. C:/git) whose direct subfolders are scanned for .codetree/graph.db. With several repos, PL/SQL calls that a repo cannot resolve itself are linked to the others.

A link means that the source names the symbol. Where codetree knows nothing but the name of what is called, there is a link only if a single symbol has that name, and never in PL/SQL.

Usage:
    python scripts/build_graph_html.py <source> [<source> ...] [-o NAME.html] [--exclude REGEX] [--open]

Files written, side by side:
    NAME.html       the viewer, open it by double-click or from a web server
    NAME.json       the graph
    NAME.json.js    the same JSON gzipped inside a script, because browsers do not let a double-clicked page fetch a file

Examples:
    python scripts/build_graph_html.py C:/git/mbag-db -o repo.html --open
    python scripts/build_graph_html.py C:/git/mbag-db C:/git/fgab-db -o repos.html
    python scripts/build_graph_html.py C:/git -o repos.html --exclude testcases
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import re
import sqlite3
import sys
import time
import webbrowser
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

VIEWER = Path(__file__).with_name("code-graph.html")
OPENER = Path(__file__).with_name("open_in_editor.py")
FORMAT_VERSION = 1

FLAG_TEST, FLAG_EXTERNAL, FLAG_ENTRY = 1, 2, 4

# Edge weight from which the source says which symbol is meant. Below, codetree matched the bare name.
CERTAIN = 1.0

PLSQL = {"pks", "pkb", "prc", "fct", "tps", "tpb", "trg"}
# Specification and body of one PL/SQL unit are two files with the same stem and become one node.
SPEC_BODY = {"pks": "package", "pkb": "package", "tps": "object_type", "tpb": "object_type"}

# PL/SQL tests that codetree does not recognize as tests: testcases folders and ut_* units.
TEST_PATH = re.compile(r"(^|/)testcases?/|(^|/)ut_[^/]*$", re.IGNORECASE)

# What PL/SQL can call without a package in front: standalone routines and constructors.
STANDALONE = {"function", "object_type"}

SPECIFIC_KIND = {
    ("class", "pks"): "package",
    ("class", "pkb"): "package",
    ("class", "tps"): "object_type",
    ("class", "tpb"): "object_type",
    ("function", "trg"): "trigger",
    **{("type", language): "plsql_type" for language in PLSQL},
}

# "icon" is the name of a Phosphor icon (https://phosphoricons.com) or any short text. "color" tints the card.
KINDS = {
    "package": {"label": "Package", "icon": "package", "container": True},
    "object_type": {"label": "Type", "icon": "cube", "container": True, "color": "#8b5cf6"},
    "class": {"label": "Class", "icon": "cube", "container": True, "color": "#0ea5e9"},
    "interface": {"label": "Interface", "icon": "plugs-connected", "container": True, "color": "#06b6d4"},
    "trait": {"label": "Trait", "icon": "puzzle-piece", "container": True, "color": "#06b6d4"},
    "struct": {"label": "Struct", "icon": "brackets-curly", "container": True, "color": "#84cc16"},
    "enum": {"label": "Enum", "icon": "list-numbers", "container": True, "color": "#eab308"},
    "module": {"label": "Module", "icon": "package", "container": True},
    "file": {"label": "File", "icon": "file-code", "container": True, "color": "#9ca3af"},
    "trigger": {"label": "Trigger", "icon": "lightning", "color": "#f97316"},
    "function": {"label": "Function", "icon": "function"},
    "method": {"label": "Routine", "icon": "function"},
    "plsql_type": {"label": "Type or cursor", "icon": "brackets-curly", "color": "#eab308"},
    "type": {"label": "Type", "icon": "brackets-curly", "color": "#eab308"},
    "external": {"label": "Not found in the scanned code", "icon": "arrow-square-out"},
}

# "tree": the relation is followed when the tree is built, until the user switches it off.
RELATIONS = {
    "CALLS": {"out": "Calls", "in": "Called by", "tree": True},
    "IMPORTS": {"out": "Imports", "in": "Imported by", "tree": True},
    "TESTS": {"out": "Tests", "in": "Tested by", "tree": False},
}

# "hidden": symbols with this flag are left out until the user switches them on.
FLAGS = [
    {"bit": FLAG_TEST, "id": "test", "label": "Tests", "icon": "flask", "hidden": True},
    {"bit": FLAG_EXTERNAL, "id": "external", "label": "Outside calls", "icon": "arrow-square-out", "hidden": True},
    {"bit": FLAG_ENTRY, "id": "entry", "label": "Entry point", "icon": "play"},
]


class Symbol(NamedTuple):
    path: str
    qn: str
    name: str
    kind: str
    parent_qn: str | None
    line: int
    doc: str
    params: str
    is_test: int
    is_entry: int


class Node(NamedTuple):
    name: str
    key: str
    kind: str
    language: str
    places: list


class Graph:
    """Nodes, places and edges of one or more repos, merged and linked."""

    def __init__(self):
        self.repos: list[dict] = []
        self.files: list[tuple[str, int, str]] = []
        self.nodes: list[Node] = []
        self.parents: list[int] = []
        self.flags: list[int] = []
        self.links: dict[tuple[str, int], set[int]] = defaultdict(set)
        self.unresolved: list[tuple[str, int, str, float]] = []

    def add_node(self, name: str, kind: str, language: str, parent: int = -1, flags: int = 0) -> int:
        plsql = language in PLSQL
        name = name.strip('"') if plsql else name
        self.nodes.append(Node(name, name.lower() if plsql else name, kind, language, []))
        self.parents.append(parent)
        self.flags.append(flags)
        return len(self.nodes) - 1

    def add_repo(self, name: str, db_path: Path, excludes: list[re.Pattern]) -> dict:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            repo = len(self.repos)
            symbols_by_file: dict[str, list[Symbol]] = defaultdict(list)
            for row in conn.execute(
                "SELECT file_path, qualified_name, name, kind, parent_qn, start_line, doc, params, is_test, is_entry_point "
                "FROM symbols ORDER BY file_path, start_line, rowid"
            ):
                symbols_by_file[row[0]].append(Symbol(*row))

            units: dict[tuple, list] = defaultdict(list)
            counts = {"files": 0, "symbols": 0, "edges": 0}
            for path, language, is_test in conn.execute("SELECT file_path, language, is_test FROM files ORDER BY file_path"):
                if any(pattern.search(path) for pattern in excludes):
                    continue
                self.files.append((path, repo, language or ""))
                stem = path.rpartition(".")[0].lower() if language in SPEC_BODY else path
                units[(stem, SPEC_BODY.get(language))].append((len(self.files) - 1, path, language or "", bool(is_test or TEST_PATH.search(path))))
                counts["files"] += 1
                counts["symbols"] += len(symbols_by_file[path])

            node_of: dict[str, int] = {}
            for files in units.values():
                self._add_unit(files, symbols_by_file, node_of)

            same_name: dict[tuple, set[int]] = defaultdict(set)
            for source_qn, target_qn, relation, weight in conn.execute(
                "SELECT source_qn, target_qn, type, weight FROM edges WHERE type <> 'CONTAINS'"
            ):
                source = node_of.get(source_qn)
                if source is None:
                    continue
                target = node_of.get(target_qn)
                if target is None:
                    if not target_qn.startswith("?::"):
                        continue
                    self.unresolved.append((relation, source, target_qn[3:], weight))
                elif weight >= CERTAIN:
                    self.links[(relation, source)].add(target)
                else:
                    same_name[(relation, source, self.nodes[target].key)].add(target)
                counts["edges"] += 1
            for (relation, source, _), targets in same_name.items():
                if len(targets) == 1 and self.nodes[source].language not in PLSQL:
                    self.links[(relation, source)] |= targets
            meta = dict(conn.execute("SELECT key, value FROM meta"))
        finally:
            conn.close()
        self.repos.append({
            "name": name,
            "root": db_path.parent.parent.resolve().as_posix(),
            "indexed": _timestamp(float(meta["last_indexed_at"])) if "last_indexed_at" in meta else None,
            **counts,
        })
        if meta.get("schema_version") == "1" and any(r == repo and language in PLSQL for _, r, language in self.files):
            print(f"note: {name} was indexed by an older codetree, so calls between its PL/SQL packages are missing. Start its codetree server once to rebuild the graph.")
        return self.repos[-1]

    def _add_unit(self, files: list, symbols_by_file: dict, node_of: dict) -> None:
        """Add the symbols of the files that form one unit: a PL/SQL specification with its body, else a single file."""
        merged: dict[tuple, int] = {}
        top: list[int] = []

        def add(symbol: Symbol, file: int, language: str, in_test: bool, parent_of) -> int:
            node = node_of.get(symbol.qn)
            if node is not None:
                return node
            node_of[symbol.qn] = -1  # a symbol that is its own ancestor (broken data) ends up at the top
            parent_symbol = parent_of(symbol)
            parent = add(parent_symbol, file, language, in_test, parent_of) if parent_symbol else -1
            plsql = language in PLSQL
            key = (parent, symbol.name.strip('"').lower()) if plsql else symbol.qn
            node = merged.get(key)
            if node is None:
                kind = SPECIFIC_KIND.get((symbol.kind, language), symbol.kind)
                node = merged[key] = self.add_node(symbol.name, kind, language, parent)
                if parent < 0:
                    top.append(node)
            self.nodes[node].places.append((file, symbol.line, symbol.params or "", symbol.doc or ""))
            self.flags[node] |= FLAG_TEST * bool(in_test or symbol.is_test) | FLAG_ENTRY * bool(symbol.is_entry)
            node_of[symbol.qn] = node
            return node

        for file, path, language, in_test in files:
            symbols = symbols_by_file[path]
            parent_of = _parent_finder(symbols)
            for symbol in symbols:
                add(symbol, file, language, in_test, parent_of)

        # codetree reports what is declared inside a trigger without a parent; the trigger comes first in its file.
        if len(top) > 1 and self.nodes[top[0]].kind == "trigger":
            for node in top[1:]:
                self.parents[node] = top[0]
            del top[1:]

        if len(top) == 1:
            owner = top[0]
        else:
            _, path, language, in_test = files[0]
            owner = self.add_node(path.rpartition("/")[2], "file", language, -1, FLAG_TEST * in_test)
            self.nodes[owner].places.extend((file, 1, "", "") for file, *_ in files)
            for node in top:
                self.parents[node] = owner
        for _, path, *_ in files:
            node_of[f"{path}::__file__"] = owner

    def link_unresolved(self) -> int:
        """Link PL/SQL calls to other repos, where codetree never looks. What remains becomes one external node per name.

        The source says what is meant: with a package in front a routine of that package, without one a routine of the own package or a standalone one. Two kinds of calls stay unlinked: a method of an object that comes from another repo, because codetree does not know its type, and `Pkg.name` without parentheses, because it could be a constant.
        """
        members: dict[tuple[str, str], set[int]] = defaultdict(set)
        standalone: dict[str, set[int]] = defaultdict(set)
        for index, node in enumerate(self.nodes):
            if node.language not in PLSQL:
                continue
            if self.parents[index] >= 0:
                members[(self.nodes[self.parents[index]].key, node.key)].add(index)
            elif node.kind in STANDALONE:
                standalone[node.key].add(index)
        external: dict[tuple[str, str], int] = {}
        linked = 0
        for relation, source, name, weight in self.unresolved:
            language = self.nodes[source].language
            is_plsql = language in PLSQL
            key = ("plsql", name.replace('"', "").lower()) if is_plsql else (language, name)
            targets = None
            if is_plsql and weight >= CERTAIN:
                package, _, routine = key[1].rpartition(".")
                targets = members.get((package or self.nodes[self.owner(source)].key, routine)) or standalone.get(key[1])
            if targets:
                linked += 1
            else:
                if key not in external:
                    external[key] = self.add_node(name, "external", language, -1, FLAG_EXTERNAL)
                targets = {external[key]}
            self.links[(relation, source)] |= targets
        self.unresolved.clear()
        return linked

    def owner(self, node: int) -> int:
        """The package, type or file that holds the node."""
        while self.parents[node] >= 0:
            node = self.parents[node]
        return node


def _parent_finder(symbols: list[Symbol]):
    """Return a function that finds the enclosing symbol of a symbol of the same file.

    parent_qn names only the nearest enclosing routine or class. For a routine inside a routine it is not the qualified name of a stored symbol, so the closest symbol of that name above the line is used.
    """
    by_qn = {symbol.qn: symbol for symbol in symbols}
    by_name: dict[str, list[Symbol]] = defaultdict(list)
    for symbol in symbols:
        by_name[symbol.name.lower()].append(symbol)

    def find(symbol: Symbol) -> Symbol | None:
        if not symbol.parent_qn:
            return None
        exact = by_qn.get(symbol.parent_qn)
        if exact is not None and exact is not symbol:
            return exact
        best = None
        for candidate in by_name.get(symbol.parent_qn.rpartition("::")[2].lower(), ()):
            if candidate is not symbol and (best is None or candidate.line <= symbol.line):
                best = candidate
        return best

    return find


def _timestamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).astimezone().isoformat(timespec="seconds")


def to_json(graph: Graph, title: str) -> dict:
    """Return the graph in the viewer's format. Lists of the same table are columns of equal length.

    repos       name, root folder, indexed (time), files, symbols, edges
    kinds       symbol kinds: label, icon, color, container (holds other symbols)
    relations   edge types: "out" and "in" are the labels for source and target, tree (follow it in the tree)
    flags       bit, label, icon, hidden (symbols with this flag are off by default)
    openers     links that open a file; {path} and {line} are filled in, setup tells how to install the handler
    columns     optional extra data per node: [{label, values}], shown in the details panel
    strings     texts used by places.params and places.doc
    files       path (relative to the repo root), repo, language
    nodes       name, kind, parent (-1: none), flags, places (how many rows of `places` belong to the node)
    places      file, line, params, doc; a PL/SQL routine has one in the body and one in the specification
    edges       one entry per relation: source, count (targets of that source), target
    """
    kinds = list(dict.fromkeys(node.kind for node in graph.nodes))
    kind_index = {kind: i for i, kind in enumerate(kinds)}
    relations = list(dict.fromkeys(relation for relation, _ in graph.links))
    strings: dict[str, int] = {"": 0}
    places = [place for node in graph.nodes for place in node.places]
    edges = [{"relation": index, "source": [], "count": [], "target": []} for index in range(len(relations))]
    for (relation, source), targets in sorted(graph.links.items()):
        group = edges[relations.index(relation)]
        group["source"].append(source)
        group["count"].append(len(targets))
        group["target"].extend(sorted(targets))

    return {
        "format": "codetree-graph",
        "version": FORMAT_VERSION,
        "title": title,
        "created": _timestamp(time.time()),
        "repos": graph.repos,
        "kinds": [{"id": kind, **KINDS.get(kind, {"label": kind.capitalize(), "icon": "code"})} for kind in kinds],
        "relations": [
            {"id": relation, **RELATIONS.get(relation, {"out": relation.capitalize(), "in": f"{relation.capitalize()} (incoming)", "tree": False})}
            for relation in relations
        ],
        "flags": FLAGS,
        "openers": [
            {
                "id": "default",
                "label": "Default editor",
                "url": "codetree://open?file={path}&line={line}",
                "setup": f'python "{OPENER}" --register',
            },
            {"id": "vscode", "label": "VS Code", "url": "vscode://file/{path}:{line}"},
        ],
        "files": {
            "path": [path for path, _, _ in graph.files],
            "repo": [repo for _, repo, _ in graph.files],
            "language": [language for _, _, language in graph.files],
        },
        "nodes": {
            "name": [node.name for node in graph.nodes],
            "kind": [kind_index[node.kind] for node in graph.nodes],
            "parent": graph.parents,
            "flags": graph.flags,
            "places": [len(node.places) for node in graph.nodes],
        },
        "places": {
            "file": [file for file, _, _, _ in places],
            "line": [line for _, line, _, _ in places],
            "params": [strings.setdefault(params, len(strings)) for _, _, params, _ in places],
            "doc": [strings.setdefault(doc, len(strings)) for _, _, _, doc in places],
        },
        "strings": list(strings),
        "edges": edges,
    }


def find_dbs(sources: list[str]) -> list[tuple[str, Path]]:
    """Resolve source arguments to (repo name, graph.db path) pairs."""
    found: dict[Path, str] = {}
    for source in sources:
        path = Path(source).resolve()
        if path.is_file():
            hits = [path]
        elif (path / ".codetree" / "graph.db").is_file():
            hits = [path / ".codetree" / "graph.db"]
        else:
            hits = sorted(path.glob("*/.codetree/graph.db"))
        if not hits:
            sys.exit(f"error: no graph.db found under {source}")
        for hit in hits:
            found[hit] = hit.parent.parent.name or hit.stem
    return sorted(((name, path) for path, name in found.items()), key=lambda item: (item[0].lower(), str(item[1])))


def write_output(data: dict, out: Path) -> list[Path]:
    """Write the JSON, its script twin and an unchanged copy of the viewer; return the paths."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    json_file = out.with_suffix(".json")
    json_file.write_text(text, encoding="utf-8")
    packed = base64.b64encode(gzip.compress(text.encode("utf-8"), 6)).decode("ascii")
    script_file = out.with_suffix(".json.js")
    script_file.write_text(f'codetreeGraph("{packed}");\n', encoding="ascii")
    viewer = VIEWER.read_bytes()
    if not out.is_file() or out.read_bytes() != viewer:
        out.write_bytes(viewer)
    return [out, json_file, script_file]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sources", nargs="+", help="repo root, graph.db path, or parent folder of repos")
    parser.add_argument("-o", "--out", default="code-graph.html", help="viewer file; the data files get the same name (default: %(default)s)")
    parser.add_argument("--title", help="title of the graph (default: names of the repos)")
    parser.add_argument("--exclude", action="append", default=[], metavar="REGEX", help="leave out files whose path matches (repeatable)")
    parser.add_argument("--open", action="store_true", help="open the viewer in the browser")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    dbs = find_dbs(args.sources)
    excludes = [re.compile(pattern, re.IGNORECASE) for pattern in args.exclude]

    graph = Graph()
    for name, db_path in dbs:
        repo = graph.add_repo(name, db_path, excludes)
        print(f"{name}: {repo['files']} files, {repo['symbols']} symbols, {repo['edges']} edges")
        if not repo["indexed"]:
            print(f"note: codetree is still indexing {name}. Export it again when its server is ready.")
    if not graph.nodes:
        sys.exit("error: nothing to show, no file was written")
    unresolved = len(graph.unresolved)
    linked = graph.link_unresolved()
    print(f"linked {linked} of {unresolved} calls that codetree left unresolved")

    names = [name for name, _ in dbs]
    title = args.title or (", ".join(names) if len(names) <= 3 else f"{len(names)} repositories")
    out = Path(args.out).resolve()
    if out.suffix.lower() not in (".html", ".htm"):
        out = out.with_name(out.name + ".html")
    data = to_json(graph, title)
    for path in write_output(data, out):
        print(f"wrote {path} ({path.stat().st_size / 1024:,.0f} KB)")
    if args.open:
        webbrowser.open(out.as_uri())


if __name__ == "__main__":
    main()
