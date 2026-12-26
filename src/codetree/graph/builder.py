import hashlib
import json
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from .store import GraphStore
from .models import SymbolNode, Edge, item_qualified_name, make_qualified_name
from ..indexer import Indexer
from ..registry import is_same_name


@lru_cache(maxsize=65536)
def _stem(path: str) -> str:
    return Path(path).stem


def _interface(skeleton: list[dict]) -> str:
    """Digest of what links in other files can depend on: the symbols with everything but lines, params and docs."""
    symbols = [{key: value for key, value in item.items() if key not in ("line", "params", "doc")} for item in skeleton]
    return hashlib.sha256(json.dumps(symbols, sort_keys=True).encode()).hexdigest()


class GraphBuilder:
    def __init__(self, root: str, store: GraphStore, report=lambda step, done=0, total=0: None):
        self._root = Path(root)
        self._store = store
        self._report = report
        self._file_imports: dict[str, set[str]] = {}  # file → set of imported module stems/symbols
        # name → symbols, loaded on first use after pass 1 (all files' symbols are then in
        # the store) instead of one SQL lookup per callee.
        self._symbols_by_name: dict[str, list[SymbolNode]] | None = None

    @staticmethod
    def _hash_source(source: bytes) -> str:
        return hashlib.sha256(source).hexdigest()

    def _is_test_file(self, rel_path: str) -> bool:
        name = Path(rel_path).name
        parts = Path(rel_path).parts
        if any(d in ("test", "tests", "spec", "__tests__") for d in parts):
            return True
        return (name.startswith("test_") or
                "_test." in name or
                ".test." in name or
                ".spec." in name or
                (name[0].isupper() and "Test" in name))

    def build(self, indexer: Indexer | None = None) -> dict:
        """Build or incrementally update the graph.

        An update gives the same graph as a build from scratch. As soon as a file is added, removed or has another interface, the links of all files are computed again, those of unchanged files from what the store keeps in raw_links.

        Args:
            indexer: optional pre-built Indexer to reuse (avoids double parsing)

        Returns stats: {files_indexed, files_skipped, symbols_created, edges_created}
        """
        if indexer is None:
            indexer = Indexer(str(self._root))
            indexer.build()

        self._report("Building graph")
        self._store.begin(on_wait=lambda: self._report("Waiting for the graph"))

        # Get current files on disk
        current_files = {}
        for rel_path, entry in indexer._index.items():
            abs_path = self._root / rel_path
            if abs_path.exists():
                current_files[rel_path] = {
                    # Indexer already holds the file bytes — no second read.
                    "hash": self._hash_source(entry.source),
                    "entry": entry,
                }

        # Lookup tables replacing per-import scans of every file (O(files²)).
        # first_file_by_key: stem or full path → first matching file, in order.
        first_file_by_key: dict[str, str] = {}
        for candidate in current_files:
            first_file_by_key.setdefault(_stem(candidate), candidate)
            first_file_by_key.setdefault(candidate, candidate)

        # Determine which files changed
        files_indexed = 0
        files_skipped = 0
        symbols_created = 0

        changed_files = {}
        interfaces: dict[str, str] = {}
        raw_links: dict[str, str] = {}

        # Writes are batched (see GraphStore._insert_many). Each pass is flushed
        # before the next one reads, so the store sees the same state as with
        # row-by-row writes.
        stored_files = {f["file_path"]: f for f in self._store.all_files()}
        stored_interfaces = self._store.interfaces()
        file_rows: list[tuple[str, str, str, bool]] = []
        new_symbols: list[SymbolNode] = []
        new_edges: list[Edge] = []

        # ── Pass 1: Insert all symbols first ──────────────────────────────
        for number, (rel_path, info) in enumerate(current_files.items()):
            existing = stored_files.get(rel_path)
            if existing and existing["sha256"] == info["hash"] and rel_path in stored_interfaces:
                files_skipped += 1
                continue

            # File is new or changed — reindex it
            self._report("Building graph", number, len(current_files))
            files_indexed += 1
            entry = info["entry"]
            is_test = self._is_test_file(rel_path)

            # Clear old data for this file (a never-indexed file has none)
            if existing:
                self._store.delete_symbols_for_file(rel_path)

            file_rows.append((rel_path, info["hash"], entry.language, is_test))
            interfaces[rel_path] = _interface(entry.skeleton)
            raw_links[rel_path] = self._extract_raw_links(entry)

            # Build symbols from skeleton
            for item in entry.skeleton:
                qn = item_qualified_name(rel_path, entry, item)
                parent_qn = make_qualified_name(rel_path, entry.spelling(item["parent"])) if item.get("parent") else None
                is_entry = item["name"] in ("main", "__main__") and not item.get("parent")
                sym = SymbolNode(
                    qualified_name=qn,
                    name=entry.spelling(item["name"]),
                    kind=item["type"],
                    file_path=rel_path,
                    start_line=item["line"],
                    end_line=None,
                    parent_qn=parent_qn,
                    doc=item.get("doc", ""),
                    params=item.get("params", ""),
                    is_test=is_test or item["name"].startswith("test_") or item["name"].startswith("Test"),
                    is_entry_point=is_entry,
                )
                new_symbols.append(sym)
                symbols_created += 1

            changed_files[rel_path] = info

        # Delete files that no longer exist
        removed_files = [rel_path for rel_path in stored_files if rel_path not in current_files]
        for rel_path in removed_files:
            self._store.delete_symbols_for_file(rel_path)
            self._store.delete_file(rel_path)

        self._store.upsert_files(file_rows)
        self._store.upsert_symbols(new_symbols)
        self._store.upsert_raw_links([(rel_path, interfaces[rel_path], raw_links[rel_path]) for rel_path in changed_files])
        self._symbols_by_name = None

        relink_all = bool(removed_files) or any(stored_interfaces.get(rel_path) != interface for rel_path, interface in interfaces.items())
        linked_files = changed_files
        if relink_all:
            linked_files = current_files
            raw_links = self._store.raw_links()

        # ── Pass 2: Build CONTAINS, CALLS and IMPORTS edges (all symbols now in store) ──
        resolvers = indexer.call_resolvers() if linked_files else {}

        for number, (rel_path, info) in enumerate(linked_files.items()):
            self._report("Linking graph", number, len(linked_files))
            entry = info["entry"]
            resolver = resolvers.get(entry.plugin)
            links = json.loads(raw_links[rel_path])

            # CONTAINS edges for methods
            for item in entry.skeleton:
                if item.get("parent"):
                    parent_qn = make_qualified_name(rel_path, entry.spelling(item["parent"]))
                    new_edges.append(Edge(parent_qn, item_qualified_name(rel_path, entry, item), "CONTAINS"))

            # Build CALLS edges with type-aware resolution
            self._file_imports[rel_path] = set(links["imported"])
            for caller, calls in links["calls"].items():
                caller_qn = rel_path + caller
                if resolver is not None:
                    for path, parent, name, weight in resolver.resolve(rel_path, calls):
                        new_edges.append(Edge(caller_qn, make_qualified_name(path, name, parent), "CALLS", weight=weight))
                    continue
                for callee_name in calls:
                    for target_qn, weight in self._resolve_callee(rel_path, callee_name):
                        new_edges.append(Edge(caller_qn, target_qn, "CALLS", weight=weight))

            # Build IMPORTS edges
            for module in links["modules"]:
                candidate = first_file_by_key.get(module)
                if candidate is not None:
                    new_edges.append(Edge(f"{rel_path}::__file__", f"{candidate}::__file__", "IMPORTS"))

        # ── Pass 3: Build TESTS edges (link test functions to tested symbols) ──
        symbols_by_lower_name: dict[str, list[SymbolNode]] | None = None
        for rel_path, info in linked_files.items():
            entry = info["entry"]
            if not self._is_test_file(rel_path):
                continue
            for item in entry.skeleton:
                if item["type"] not in ("function", "method"):
                    continue
                name = item["name"]
                # Convention: test_foo tests foo, TestFoo tests Foo
                tested_name = None
                if name.startswith("test_"):
                    tested_name = name[5:]  # strip test_ prefix
                elif name.startswith("Test"):
                    tested_name = name[4:]  # strip Test prefix
                if not tested_name:
                    continue
                if symbols_by_lower_name is None:
                    symbols_by_lower_name = defaultdict(list)
                    for symbol_name, symbols in self._all_symbols_by_name().items():
                        symbols_by_lower_name[symbol_name.lower()].extend(symbols)
                targets = symbols_by_lower_name.get(tested_name.lower(), [])
                if targets:
                    test_qn = item_qualified_name(rel_path, entry, item)
                    for t in targets:
                        if not t.is_test and is_same_name(t.file_path, t.name, tested_name):
                            new_edges.append(Edge(test_qn, t.qualified_name, "TESTS"))

        if linked_files:
            self._report("Saving graph")
        edges_created = self._store.replace_edges(new_edges, None if relink_all else list(linked_files))

        self._store.set_meta("last_indexed_at", str(time.time()))
        self._store.commit()

        return {
            "files_indexed": files_indexed,
            "files_skipped": files_skipped,
            "symbols_created": symbols_created,
            "edges_created": edges_created,
        }

    def _extract_raw_links(self, entry) -> str:
        """Calls and imports of a file as its source states them, before anything is resolved."""
        statements = [imp["text"].split() for imp in entry.plugin.extract_imports(entry.source)]
        return json.dumps({
            "calls": {
                item_qualified_name("", entry, item): entry.plugin.raw_calls(entry.source, item)
                for item in entry.skeleton if item["type"] in ("function", "method")
            },
            "modules": [parts[1] for parts in statements if len(parts) >= 2 and parts[0] in ("import", "from")],
            "imported": sorted(self._parse_file_imports(entry)),
        }, separators=(",", ":"))

    def _parse_file_imports(self, entry) -> set[str]:
        """Extract imported module stems and symbol names from a file's imports."""
        imported = set()
        imports = entry.plugin.extract_imports(entry.source)
        for imp in imports:
            text = imp["text"]
            parts = text.split()
            # Python: "import foo", "from foo import bar, baz"
            # JS/TS: "import { bar } from 'foo'"
            # Go: "import \"foo\""
            # C/C++: "#include <foo.h>", "#include \"foo.h\""
            # Ruby: "require 'foo'"
            for part in parts:
                # Strip punctuation: quotes, braces, angle brackets, semicolons
                cleaned = part.strip("\"'<>;{}()")
                if cleaned and not cleaned.startswith(("#", "//")) and cleaned not in (
                    "import", "from", "require", "require_relative", "include", "using",
                    "as", "*", ",",
                ):
                    # Add the stem (e.g., "foo" from "foo.py" or "foo/bar")
                    stem = Path(cleaned).stem
                    imported.add(stem)
                    imported.add(cleaned)
                    # Also add individual path components
                    for component in Path(cleaned).parts:
                        imported.add(component)
        return imported

    def _all_symbols_by_name(self) -> dict[str, list[SymbolNode]]:
        if self._symbols_by_name is None:
            self._symbols_by_name = self._store.symbols_by_name_map()
        return self._symbols_by_name

    def _resolve_callee(self, caller_file: str, callee_name: str) -> list[tuple[str, float]]:
        """Resolve a callee name to qualified names with import-aware weighting.

        Returns list of (qualified_name, weight) tuples.
        Weight 1.0 = import-confirmed, 0.5 = name-only match.
        """
        targets = self._all_symbols_by_name().get(callee_name, [])
        if not targets:
            return [(f"?::{callee_name}", 0.5)]

        caller_imports = self._file_imports.get(caller_file, set())
        same_file = []
        import_confirmed = []
        name_only = []

        for t in targets:
            if t.file_path == caller_file:
                # Same file — always high confidence
                same_file.append((t.qualified_name, 1.0))
            elif t.file_path in caller_imports or _stem(t.file_path) in caller_imports:
                import_confirmed.append((t.qualified_name, 1.0))
            else:
                name_only.append((t.qualified_name, 0.5))

        # If we have import-confirmed or same-file matches, prefer those
        confirmed = same_file + import_confirmed
        if confirmed:
            return confirmed
        return name_only
