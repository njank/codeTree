import sqlite3
import threading
import time
from pathlib import Path
from .models import SymbolNode, Edge
from ..registry import is_same_name

# Raise it when the tables change.
SCHEMA_VERSION = "6"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS files (
    file_path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    language TEXT,
    is_test INTEGER DEFAULT 0,
    indexed_at REAL
);

CREATE TABLE IF NOT EXISTS symbols (
    qualified_name TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    parent_qn TEXT,
    file_path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER,
    doc TEXT DEFAULT '',
    params TEXT DEFAULT '',
    is_test INTEGER DEFAULT 0,
    is_entry_point INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS edges (
    source_qn TEXT NOT NULL,
    target_qn TEXT NOT NULL,
    type TEXT NOT NULL,
    weight REAL DEFAULT 1.0,
    PRIMARY KEY (source_qn, target_qn, type)
);

-- Calls and imports before they are resolved. Links into a file stay valid as long as its interface does.
CREATE TABLE IF NOT EXISTS raw_links (
    file_path TEXT PRIMARY KEY,
    interface TEXT NOT NULL,
    links TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path);
CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);
DROP INDEX IF EXISTS idx_edges_source;
DROP INDEX IF EXISTS idx_edges_target;
-- Without the type SQLite prefers idx_edges_type and reads every call for each lookup.
CREATE INDEX IF NOT EXISTS idx_edges_source_type ON edges(source_qn, type);
CREATE INDEX IF NOT EXISTS idx_edges_target_type ON edges(target_qn, type);
CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(type);
CREATE INDEX IF NOT EXISTS idx_edges_unresolved ON edges(target_qn COLLATE NOCASE)
    WHERE target_qn >= '?::' AND target_qn < '?:;';
"""


def _range_of(file_path: str) -> tuple[str, str]:
    """Bounds of the qualified names in a file: every "file::name" sorts in ["file::", "file:;").

    Unlike LIKE, a range scan uses the index and is exact (no case folding, no '_' wildcard).
    """
    return file_path + "::", file_path + ":;"


def _when_unlocked(action, max_wait: float, on_wait=lambda: None):
    """Run `action`, again and again while another server locks the graph, with on_wait() in between."""
    deadline = time.monotonic() + max_wait
    while True:
        try:
            return action()
        except sqlite3.OperationalError as error:
            if "locked" not in str(error) or time.monotonic() > deadline:
                raise
        on_wait()
        time.sleep(0.1)


class GraphStore:
    _MAX_WAIT = 3600  # seconds; the first build of a large repo takes minutes

    def __init__(self, root: str):
        self._root = Path(root)
        self._db_path = self._root / ".codetree" / "graph.db"
        self._conn: sqlite3.Connection | None = None
        self._in_transaction = False
        self._lock = threading.Lock()

    def open(self):
        with self._lock:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            # Another server may be creating the indexes of a large graph right now.
            self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=60)
            # Fails at once, whatever the timeout, if another server creates the file at the same time.
            _when_unlocked(lambda: self._conn.execute("PRAGMA journal_mode=WAL"), 60)
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(_SCHEMA_SQL)
            # Enforce schema version: on mismatch, drop all data so the
            # graph is rebuilt from scratch (e.g. v1 -> v2 path normalization).
            cur = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'")
            row = cur.fetchone()
            if row is not None and row[0] != SCHEMA_VERSION:
                self._conn.executescript(
                    "DELETE FROM edges; DELETE FROM symbols; "
                    "DELETE FROM files; DELETE FROM raw_links; DELETE FROM meta;"
                )
                row = None
            if row is None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
                self._conn.commit()
            self._conn.execute("PRAGMA busy_timeout=5000")

    def close(self):
        with self._lock:
            if self._conn:
                self._conn.close()
                self._conn = None

    def begin(self, on_wait=lambda: None):
        """Begin a transaction. Commits are deferred until commit() is called.

        Waits while another server builds the same graph, to go on from what it has committed, and calls on_wait() meanwhile.
        """
        def begin():
            with self._lock:  # not while waiting: close() needs it too
                if not self._conn.in_transaction:
                    self._conn.execute("BEGIN IMMEDIATE")
                self._in_transaction = True

        _when_unlocked(begin, self._MAX_WAIT, on_wait)

    def commit(self):
        """Commit the current transaction."""
        with self._lock:
            if self._conn:
                self._conn.commit()
            self._in_transaction = False

    def rollback(self):
        """Discard the current transaction (e.g. after a failed build)."""
        with self._lock:
            if self._conn:
                self._conn.rollback()
            self._in_transaction = False

    def _auto_commit(self):
        """Commit unless inside an explicit transaction.

        NOTE: This method acquires self._lock. Do NOT call it from inside a
        ``with self._lock:`` block — that would deadlock. Instead, inline the
        commit logic directly in mutating methods.
        """
        with self._lock:
            if not self._in_transaction and self._conn:
                self._conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """Execute a SQL query and return the cursor. Public API for queries."""
        # Check conn without lock first (fast path); if None, call open() which
        # acquires the lock itself. Then re-enter the lock for the actual execute.
        if self._conn is None:
            self.open()
        with self._lock:
            return self._conn.execute(sql, params)

    # -- Meta --------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            cur = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,))
            row = cur.fetchone()
            return row[0] if row else None

    def set_meta(self, key: str, value: str):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, value),
            )
            if not self._in_transaction:
                self._conn.commit()

    # -- Files -------------------------------------------------------------

    def upsert_file(self, file_path: str, sha256: str, language: str, is_test: bool):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO files (file_path, sha256, language, is_test, indexed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (file_path, sha256, language, int(is_test), time.time()),
            )
            if not self._in_transaction:
                self._conn.commit()

    def upsert_files(self, rows: list[tuple[str, str, str, bool]]):
        """Batch upsert_file: rows of (file_path, sha256, language, is_test)."""
        now = time.time()
        self._insert_many(
            "INSERT OR REPLACE INTO files (file_path, sha256, language, is_test, indexed_at) VALUES ",
            [(fp, sha, lang, int(is_test), now) for fp, sha, lang, is_test in rows],
        )

    # -- Batch writes --------------------------------------------------------

    # Bound parameters per statement; 999 is the lowest SQLITE_MAX_VARIABLE_NUMBER.
    _MAX_VARIABLES = 999

    def _insert_many(self, sql_head: str, rows: list[tuple]):
        """Insert rows with multi-row VALUES statements, preserving row order.

        sqlite3 releases the GIL around every statement step — once per row even
        with executemany. A background build then re-waits for the GIL behind any
        CPU-bound tool call on every row; one statement per chunk avoids that.
        """
        if not rows:
            return
        width = len(rows[0])
        per_statement = max(1, self._MAX_VARIABLES // width)
        row_sql = "(" + ",".join("?" * width) + ")"
        with self._lock:
            for start in range(0, len(rows), per_statement):
                chunk = rows[start:start + per_statement]
                self._conn.execute(
                    sql_head + ",".join([row_sql] * len(chunk)),
                    [value for row in chunk for value in row],
                )
            if not self._in_transaction:
                self._conn.commit()

    def get_file(self, file_path: str) -> dict | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT file_path, sha256, language, is_test, indexed_at FROM files WHERE file_path=?",
                (file_path,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "file_path": row[0],
                "sha256": row[1],
                "language": row[2],
                "is_test": bool(row[3]),
                "indexed_at": row[4],
            }

    def delete_file(self, file_path: str):
        with self._lock:
            self._conn.execute("DELETE FROM files WHERE file_path=?", (file_path,))
            self._conn.execute("DELETE FROM raw_links WHERE file_path=?", (file_path,))
            if not self._in_transaction:
                self._conn.commit()

    def upsert_raw_links(self, rows: list[tuple[str, str, str]]):
        """Rows of (file_path, interface, links)."""
        self._insert_many("INSERT OR REPLACE INTO raw_links (file_path, interface, links) VALUES ", rows)

    def interfaces(self) -> dict[str, str]:
        with self._lock:
            return dict(self._conn.execute("SELECT file_path, interface FROM raw_links").fetchall())

    def raw_links(self) -> dict[str, str]:
        with self._lock:
            return dict(self._conn.execute("SELECT file_path, links FROM raw_links").fetchall())

    def all_files(self) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT file_path, sha256, language, is_test, indexed_at FROM files"
            )
            return [
                {"file_path": r[0], "sha256": r[1], "language": r[2], "is_test": bool(r[3]), "indexed_at": r[4]}
                for r in cur.fetchall()
            ]

    # -- Symbols -----------------------------------------------------------

    def upsert_symbol(self, sym: SymbolNode):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO symbols "
                "(qualified_name, name, kind, parent_qn, file_path, start_line, end_line, "
                "doc, params, is_test, is_entry_point) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sym.qualified_name, sym.name, sym.kind, sym.parent_qn,
                    sym.file_path, sym.start_line, sym.end_line,
                    sym.doc, sym.params, int(sym.is_test), int(sym.is_entry_point),
                ),
            )
            if not self._in_transaction:
                self._conn.commit()

    def upsert_symbols(self, syms: list[SymbolNode]):
        """Batch upsert_symbol; later duplicates replace earlier ones, as one by one."""
        self._insert_many(
            "INSERT OR REPLACE INTO symbols "
            "(qualified_name, name, kind, parent_qn, file_path, start_line, end_line, "
            "doc, params, is_test, is_entry_point) VALUES ",
            [
                (
                    sym.qualified_name, sym.name, sym.kind, sym.parent_qn,
                    sym.file_path, sym.start_line, sym.end_line,
                    sym.doc, sym.params, int(sym.is_test), int(sym.is_entry_point),
                )
                for sym in syms
            ],
        )

    def symbols_by_name_map(self) -> dict[str, list[SymbolNode]]:
        """All symbols grouped by name, each list in the order symbols_by_name() returns."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT qualified_name, name, kind, parent_qn, file_path, start_line, end_line, "
                "doc, params, is_test, is_entry_point FROM symbols ORDER BY name, rowid"
            )
            by_name: dict[str, list[SymbolNode]] = {}
            for r in cur.fetchall():
                by_name.setdefault(r[1], []).append(SymbolNode(
                    qualified_name=r[0], name=r[1], kind=r[2], parent_qn=r[3],
                    file_path=r[4], start_line=r[5], end_line=r[6],
                    doc=r[7] or "", params=r[8] or "",
                    is_test=bool(r[9]), is_entry_point=bool(r[10]),
                ))
            return by_name

    def get_symbol(self, qualified_name: str) -> SymbolNode | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT qualified_name, name, kind, parent_qn, file_path, start_line, end_line, "
                "doc, params, is_test, is_entry_point FROM symbols WHERE qualified_name=?",
                (qualified_name,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return SymbolNode(
                qualified_name=row[0], name=row[1], kind=row[2], parent_qn=row[3],
                file_path=row[4], start_line=row[5], end_line=row[6],
                doc=row[7] or "", params=row[8] or "",
                is_test=bool(row[9]), is_entry_point=bool(row[10]),
            )

    def symbols_by_name(self, name: str) -> list[SymbolNode]:
        """Symbols that `name` can mean, in any case where their language ignores it."""
        name = name.strip('"')
        with self._lock:
            cur = self._conn.execute(
                "SELECT qualified_name, name, kind, parent_qn, file_path, start_line, end_line, "
                "doc, params, is_test, is_entry_point FROM symbols WHERE name=? COLLATE NOCASE",
                (name,),
            )
            return [
                SymbolNode(
                    qualified_name=r[0], name=r[1], kind=r[2], parent_qn=r[3],
                    file_path=r[4], start_line=r[5], end_line=r[6],
                    doc=r[7] or "", params=r[8] or "",
                    is_test=bool(r[9]), is_entry_point=bool(r[10]),
                )
                for r in cur.fetchall()
                if is_same_name(r[4], r[1], name)
            ]

    def symbols_by_file(self, file_path: str) -> list[SymbolNode]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT qualified_name, name, kind, parent_qn, file_path, start_line, end_line, "
                "doc, params, is_test, is_entry_point FROM symbols WHERE file_path=?",
                (file_path,),
            )
            return [
                SymbolNode(
                    qualified_name=r[0], name=r[1], kind=r[2], parent_qn=r[3],
                    file_path=r[4], start_line=r[5], end_line=r[6],
                    doc=r[7] or "", params=r[8] or "",
                    is_test=bool(r[9]), is_entry_point=bool(r[10]),
                )
                for r in cur.fetchall()
            ]

    def delete_symbols_for_file(self, file_path: str):
        with self._lock:
            self._conn.execute("DELETE FROM symbols WHERE file_path=?", (file_path,))
            if not self._in_transaction:
                self._conn.commit()

    # -- Edges -------------------------------------------------------------

    def upsert_edge(self, edge: Edge):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO edges (source_qn, target_qn, type, weight) "
                "VALUES (?, ?, ?, ?)",
                (edge.source_qn, edge.target_qn, edge.type, edge.weight),
            )
            if not self._in_transaction:
                self._conn.commit()

    def upsert_edges(self, edges: list[Edge]):
        """Batch upsert_edge; later duplicates replace earlier ones, as one by one."""
        self._insert_many(
            "INSERT OR REPLACE INTO edges (source_qn, target_qn, type, weight) VALUES ",
            [(e.source_qn, e.target_qn, e.type, e.weight) for e in edges],
        )

    def replace_edges(self, edges: list[Edge], files: list[str] | None = None) -> int:
        """Make `edges` all edges that start in `files`, or in the repo, and write only what differs. Returns the number of new and changed ones."""
        with self._lock:
            self._conn.execute(
                "CREATE TEMP TABLE wanted_edges (source_qn TEXT, target_qn TEXT, type TEXT, weight REAL, "
                "PRIMARY KEY (source_qn, target_qn, type)) WITHOUT ROWID"
            )
        self._insert_many(
            "INSERT OR REPLACE INTO wanted_edges (source_qn, target_qn, type, weight) VALUES ",
            [(e.source_qn, e.target_qn, e.type, e.weight) for e in edges],
        )
        obsolete = (
            "DELETE FROM edges WHERE NOT EXISTS (SELECT 1 FROM wanted_edges w WHERE w.source_qn = edges.source_qn "
            "AND w.target_qn = edges.target_qn AND w.type = edges.type AND w.weight = edges.weight)"
        )
        with self._lock:
            if files is None:
                self._conn.execute(obsolete)
            else:
                for file_path in files:
                    self._conn.execute(f"{obsolete} AND source_qn >= ? AND source_qn < ?", _range_of(file_path))
            written = self._conn.execute(
                "INSERT INTO edges (source_qn, target_qn, type, weight) "
                "SELECT source_qn, target_qn, type, weight FROM wanted_edges w WHERE NOT EXISTS (SELECT 1 FROM edges e "
                "WHERE e.source_qn = w.source_qn AND e.target_qn = w.target_qn AND e.type = w.type)"
            ).rowcount
            self._conn.execute("DROP TABLE wanted_edges")
            if not self._in_transaction:
                self._conn.commit()
            return written

    def edges_from(self, source_qn: str, edge_type: str | None = None) -> list[Edge]:
        with self._lock:
            if edge_type:
                cur = self._conn.execute(
                    "SELECT source_qn, target_qn, type, weight FROM edges "
                    "WHERE source_qn=? AND type=?",
                    (source_qn, edge_type),
                )
            else:
                cur = self._conn.execute(
                    "SELECT source_qn, target_qn, type, weight FROM edges WHERE source_qn=?",
                    (source_qn,),
                )
            return [Edge(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]

    def edges_to(self, target_qn: str, edge_type: str | None = None) -> list[Edge]:
        with self._lock:
            if edge_type:
                cur = self._conn.execute(
                    "SELECT source_qn, target_qn, type, weight FROM edges "
                    "WHERE target_qn=? AND type=?",
                    (target_qn, edge_type),
                )
            else:
                cur = self._conn.execute(
                    "SELECT source_qn, target_qn, type, weight FROM edges WHERE target_qn=?",
                    (target_qn,),
                )
            return [Edge(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]

    def unresolved_edges_to(self, name: str) -> list[Edge]:
        """Calls of `name`, in any case, whose target was not in the repo when the caller was indexed."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT source_qn, target_qn, type, weight FROM edges "
                "WHERE target_qn >= '?::' AND target_qn < '?:;' "
                "AND target_qn=? COLLATE NOCASE AND type='CALLS'",
                (f"?::{name}",),
            )
            return [Edge(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]

    # -- Stats -------------------------------------------------------------

    def stats(self) -> dict:
        with self._lock:
            files = self._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            symbols = self._conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            edges = self._conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            return {"files": files, "symbols": symbols, "edges": edges}
