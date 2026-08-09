#!/usr/bin/env python3
"""Generate an interactive 3D code graph (three.js) from codetree graph.db files.

Reads the SQLite graph that codetree maintains at <repo>/.codetree/graph.db
and renders it as a self-contained HTML file using 3d-force-graph
(three.js based, loaded from CDN). No dependencies beyond the stdlib.

Accepts one or more repos in a single graph. A source argument may be a
repo root, a graph.db path, or a parent folder (e.g. C:/git) whose direct
subfolders are scanned for .codetree/graph.db.

Usage:
    python scripts/build_graph_html.py <source> [<source> ...] [options]

Options:
    -o, --out FILE        output HTML file (default: code-graph.html)
    --level LEVEL         package | proc | file (default: package)
                          package: one node per container (class, PL/SQL
                                   package, ...), spec/body merged by name
                          proc:    one node per symbol with call edges
                          file:    one node per source file
    --merge-packages      package level only: merge same-named packages
                          across repos into one node (default: one node
                          per repo, since each graph.db is self-contained)
    --edge-types LIST     comma separated edge types (default: CALLS)
    --exclude REGEX       skip symbols whose file path matches (repeatable)
    --include-tests       keep test symbols (excluded by default)
    --min-weight N        drop aggregated edges below this weight (default: 1)
    --min-degree N        drop nodes with fewer than N connections (default: 0)
    --json                additionally write the graph data as JSON

Examples:
    python scripts/build_graph_html.py C:/git/mbag-db -o mbag.html
    python scripts/build_graph_html.py C:/git -o all-repos.html
    python scripts/build_graph_html.py C:/git/mbag-db C:/git/ocs-db --level proc --exclude testcases
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

TEMPLATE = Path(__file__).parent / "graph-template.html"

WARN_NODES = 20000
WARN_LINKS = 100000


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("sources", nargs="+",
                        help="repo root, graph.db path, or parent folder of repos")
    parser.add_argument("-o", "--out", default="code-graph.html")
    parser.add_argument("--level", choices=["package", "proc", "file"], default="package")
    parser.add_argument("--merge-packages", action="store_true")
    parser.add_argument("--edge-types", default="CALLS")
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--include-tests", action="store_true")
    parser.add_argument("--min-weight", type=float, default=1.0)
    parser.add_argument("--min-degree", type=int, default=0)
    parser.add_argument("--json", action="store_true")
    return parser.parse_args()


def find_dbs(sources: list[str]) -> list[tuple[str, Path]]:
    """Resolve source arguments to (repo_name, graph.db path) pairs."""
    found: dict[str, Path] = {}
    for source in sources:
        path = Path(source)
        if path.is_file():
            found[path.parent.parent.name or path.stem] = path
            continue
        direct = path / ".codetree" / "graph.db"
        if direct.is_file():
            found[path.resolve().name] = direct
            continue
        if path.is_dir():
            hits = sorted(path.glob("*/.codetree/graph.db"))
            for hit in hits:
                found[hit.parent.parent.name] = hit
            if hits:
                continue
        sys.exit(f"error: no graph.db found under {path}")
    if not found:
        sys.exit("error: no graph.db found")
    return sorted(found.items())


def load_symbols(conn: sqlite3.Connection, args: argparse.Namespace) -> dict[str, dict]:
    excludes = [re.compile(pattern, re.IGNORECASE) for pattern in args.exclude]
    symbols: dict[str, dict] = {}
    rows = conn.execute(
        "SELECT qualified_name, name, kind, parent_qn, file_path, start_line, is_test FROM symbols"
    )
    for qn, name, kind, parent_qn, file_path, start_line, is_test in rows:
        if not args.include_tests and is_test:
            continue
        if any(pattern.search(file_path) for pattern in excludes):
            continue
        symbols[qn] = {
            "qn": qn,
            "name": name,
            "kind": kind,
            "parent_qn": parent_qn,
            "file": file_path,
            "line": start_line,
            "is_test": bool(is_test),
        }
    return symbols


def container_of(symbol: dict) -> str:
    """Container name for package level, lowercased.

    Qualified names look like 'path/file.pkb::Package.method' or
    'path/file.py::function'. Spec and body of the same PL/SQL package get
    the same key because grouping is by container *name*, not by file.
    """
    local = symbol["qn"].split("::", 1)[-1]
    if "." in local:
        return local.rsplit(".", 1)[0].lower()
    if symbol["kind"] in ("class", "struct", "interface", "trait", "enum", "module"):
        return symbol["name"].lower()
    return Path(symbol["file"]).stem.lower()


def load_edges(conn: sqlite3.Connection, edge_types: list[str]) -> list[tuple[str, str, float]]:
    placeholders = ",".join("?" for _ in edge_types)
    rows = conn.execute(
        f"SELECT source_qn, target_qn, weight FROM edges WHERE type IN ({placeholders})",
        edge_types,
    )
    return [(s, t, w or 1.0) for s, t, w in rows]


def build_graph(repos: list[tuple[str, dict, list]], args: argparse.Namespace) -> dict:
    multi = len(repos) > 1
    nodes: dict[str, dict] = {}
    links: dict[tuple[str, str], float] = defaultdict(float)
    counts: dict[str, int] = defaultdict(int)

    def key_of(repo: str, symbol: dict) -> str:
        if args.level == "proc":
            base = symbol["qn"]
        elif args.level == "file":
            base = symbol["file"]
        else:
            base = container_of(symbol)
            if args.merge_packages:
                return base
        return f"{repo}:{base}" if multi else base

    for repo, symbols, _ in repos:
        for symbol in symbols.values():
            key = key_of(repo, symbol)
            counts[key] += 1
            if key in nodes:
                continue
            if args.level == "proc":
                name = symbol["name"]
                group = container_of(symbol)
                kind = symbol["kind"]
                file_ref = f"{repo}/{symbol['file']}:{symbol['line']}" if multi \
                    else f"{symbol['file']}:{symbol['line']}"
            elif args.level == "file":
                name = Path(symbol["file"]).name
                group = repo if multi else str(Path(symbol["file"]).parent)
                kind = "file"
                file_ref = f"{repo}/{symbol['file']}" if multi else symbol["file"]
            else:
                name = container_of(symbol)
                group = repo if multi and not args.merge_packages else name
                local = symbol["qn"].split("::", 1)[-1]
                kind = "package" if "." in local else symbol["kind"]
                file_ref = f"{repo}/{symbol['file']}" if multi else symbol["file"]
            nodes[key] = {
                "id": key,
                "name": name,
                "kind": kind,
                "group": group,
                "file": file_ref,
                "subCount": 0,
            }

    if args.level != "proc":
        for key, node in nodes.items():
            node["subCount"] = counts[key]

    for repo, symbols, edges in repos:
        for source_qn, target_qn, weight in edges:
            source_symbol = symbols.get(source_qn)
            target_symbol = symbols.get(target_qn)
            if source_symbol is None or target_symbol is None:
                continue
            source_key = key_of(repo, source_symbol)
            target_key = key_of(repo, target_symbol)
            if source_key == target_key:
                continue
            links[(source_key, target_key)] += weight

    kept_links = {k: w for k, w in links.items() if w >= args.min_weight}

    if args.min_degree > 0:
        degrees: dict[str, int] = defaultdict(int)
        for source_key, target_key in kept_links:
            degrees[source_key] += 1
            degrees[target_key] += 1
        nodes = {k: n for k, n in nodes.items() if degrees[k] >= args.min_degree}
        kept_links = {
            (s, t): w for (s, t), w in kept_links.items() if s in nodes and t in nodes
        }

    return {
        "nodes": list(nodes.values()),
        "links": [
            {"source": s, "target": t, "weight": round(w, 2)}
            for (s, t), w in kept_links.items()
        ],
    }


def render_html(graph: dict, meta: dict) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    return template.replace(
        "/*__GRAPH_DATA__*/null", json.dumps(graph)
    ).replace(
        "/*__META__*/null", json.dumps(meta)
    )


def main() -> None:
    args = parse_args()
    dbs = find_dbs(args.sources)
    edge_types = [t.strip().upper() for t in args.edge_types.split(",") if t.strip()]

    repos: list[tuple[str, dict, list]] = []
    for repo, db_path in dbs:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            symbols = load_symbols(conn, args)
            edges = load_edges(conn, edge_types)
        finally:
            conn.close()
        print(f"{repo}: {len(symbols)} symbols, {len(edges)} {'/'.join(edge_types)} edges")
        repos.append((repo, symbols, edges))

    graph = build_graph(repos, args)
    print(f"graph: {len(graph['nodes'])} nodes, {len(graph['links'])} links")

    if len(graph["nodes"]) > WARN_NODES or len(graph["links"]) > WARN_LINKS:
        print(
            "warning: this graph is large and may render slowly; consider "
            "--level package, --exclude, or --min-weight to reduce it"
        )

    source_name = ", ".join(repo for repo, _ in dbs)
    meta = {
        "mode": args.level,
        "source": source_name,
        "dag": False,
        "files": None,
    }

    out_file = Path(args.out).resolve()
    out_file.write_text(render_html(graph, meta), encoding="utf-8")
    print(f"wrote {out_file}")

    if args.json:
        json_file = out_file.with_suffix(".json")
        json_file.write_text(json.dumps(graph, indent=1), encoding="utf-8")
        print(f"wrote {json_file}")


if __name__ == "__main__":
    main()
