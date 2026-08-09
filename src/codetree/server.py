import atexit
import functools
import sys
import threading
import time
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from pathlib import Path
from . import __version__
from .indexer import Indexer, _norm_rel
from .cache import Cache
from .cancellation import CANCELLED_REQUESTS, CancelledWork


INSTRUCTIONS = """\
codeTree answers structural questions about one indexed repository using \
tree-sitter parsing and a symbol graph, so you can navigate code without \
reading whole files.

Start with get_repository_map on an unfamiliar repo: it names the entry \
points, hotspots and languages. Use resolve_symbol to turn a bare name like \
'add' into a qualified symbol before calling tools that want one. \
get_file_skeleton is the cheap way to see what a file contains; get_symbol \
fetches a single definition's source.

Every file_path argument is relative to the repo root and uses forward \
slashes. Every tool is read-only: nothing here modifies the repository.

On a cold start the index may still be building. Tools then answer "still \
indexing" with retry: true rather than failing. That is not an error: call \
index_status and retry once it reports ready.\
"""
"""Server usage guidance, sent in server/discover and the legacy initialize
result. Clients may put this in the model's system prompt, so it has to earn
its tokens: orientation, the two conventions that are easy to get wrong
(repo-relative POSIX paths, read-only), and the retry contract from step 2.
"""


# ── Graph store lifecycle ────────────────────────────────────────────────────
# Every server opens a SQLite graph store and holds the handle for the life
# of the process. Windows refuses to delete a file while a handle on it is
# open, so anything that creates a server inside a temporary directory (the
# test suite, most of all) needs a deterministic close. Relying on atexit
# alone also leaked one callback per created server, each pinning its store
# alive until interpreter exit.
_OPEN_STORES: list[tuple[str, object]] = []
_STORES_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False


def _canonical_root(root: str) -> str:
    try:
        return str(Path(root).resolve())
    except OSError:  # unresolvable path: fall back to the literal string
        return str(root)


def _register_store(root: str, store) -> None:
    """Track an open graph store so it can be closed deterministically."""
    global _ATEXIT_REGISTERED
    with _STORES_LOCK:
        _OPEN_STORES.append((_canonical_root(root), store))
        if not _ATEXIT_REGISTERED:
            atexit.register(close_all_stores)
            _ATEXIT_REGISTERED = True


def close_store(root: str) -> None:
    """Close any graph store opened for `root`. Idempotent."""
    target = _canonical_root(root)
    with _STORES_LOCK:
        matching = [entry for entry in _OPEN_STORES if entry[0] == target]
        _OPEN_STORES[:] = [e for e in _OPEN_STORES if e[0] != target]
    for _root, store in matching:
        store.close()


def close_all_stores() -> None:
    """Close every graph store this process opened. Idempotent."""
    with _STORES_LOCK:
        entries = list(_OPEN_STORES)
        _OPEN_STORES.clear()
    for _root, store in entries:
        store.close()


def _log(msg: str) -> None:
    """Startup progress to stderr. NEVER stdout: that carries the MCP
    protocol. Claude Desktop pipes stderr to logs/mcp-server-<name>.log,
    so this is how users can watch indexing progress."""
    print(f"[codetree] {msg}", file=sys.stderr, flush=True)


def _first_attr(obj, *names, default=None):
    """First non-None attribute among `names` - tolerates MCP SDK v1
    camelCase (`protocolVersion`) and SDK v2 snake_case (`protocol_version`)
    model spellings.

    Pass the snake_case name first: SDK v2 keeps the camelCase spelling as a
    deprecation shim that warns on access, and a future major will drop it.
    """
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


class _CancelWatch(Middleware):
    """Records the request id from `notifications/cancelled`.

    The id has to be correlated: a sessionless client can have several calls
    in flight, and a bare "something was cancelled" flag would abort work
    nobody cancelled. FastMCP hands the cancelled notification's params
    through as `context.message`, which is a plain dict here rather than a
    model with `.params` - the same shape inconsistency the protocol probe
    works around. Both spellings are tried, and `tests/test_cancellation.py`
    fails loudly if neither matches after an SDK bump.
    """

    async def on_notification(self, context, call_next):
        try:
            if context.method == "notifications/cancelled":
                request_id = _cancelled_request_id(context.message)
                if request_id is not None:
                    CANCELLED_REQUESTS.cancel(request_id)
                    _log(f"client cancelled request {request_id}")
        except Exception as exc:
            _log(f"cancel watch failed: {exc}")
        return await call_next(context)


def _cancelled_request_id(message):
    """Pull `requestId` out of a cancelled notification, either shape."""
    if isinstance(message, dict):
        return message.get("requestId", message.get("request_id"))
    params = getattr(message, "params", None) or message
    return _first_attr(params, "request_id", "requestId")


def _cancel_check():
    """Return a no-argument callable reporting whether this request was
    cancelled. Falls back to "never cancelled" outside a request."""
    try:
        from fastmcp.server.dependencies import get_context
        request_id = get_context().request_id
    except Exception:
        return lambda: False
    return lambda: CANCELLED_REQUESTS.is_cancelled(request_id)


READY_TIMEOUT_S = 20.0
"""How long a gated tool waits for startup indexing before answering with a
retry hint instead of holding the client's request open.

The modern era removed the handshake, so a client's first message can be
`tools/call` while background indexing is still running. An unbounded wait
also pins an anyio worker thread, and there are only 40: measured, 40 calls
blocked on indexing starve even `index_status`, the one tool documented as
never blocking. Module level so tests can shorten it.
"""

CATALOG_CACHE_TTL_S = 3600
"""Freshness hint (SEP-2549) for our cacheable list results, in seconds.

Our tool catalog is fixed when the server object is built and cannot change
while the process lives, so an hour is honest rather than optimistic. It
lets a client skip `tools/list` on reconnect, which is the point: a stable
catalog keeps the upstream prompt cache stable too.

FastMCP applies one hint uniformly to every cacheable method. Today that is
only `tools/list` and `server/discover`, since codeTree registers no
resources or prompts. Adding resources later means revisiting this: repo
content is neither hour-stable nor `public`.

The scope is `public` because the catalog holds no repo-specific or
per-caller data; it is byte-identical for every caller of every codeTree
server. Left unset, FastMCP emits `ttlMs: 0` / `private`, which is
conformant but tells clients never to cache.
"""

READ_ONLY_TOOL = {
    "readOnlyHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
    "destructiveHint": False,
}
"""Behaviour annotations shared by every codeTree tool.

All 23 read the index and the repo and write nothing, so none of them needs
a confirmation prompt. `openWorldHint` is False because the domain is the
one indexed repository: even git_history only shells out to the local git.
"""

MODERN_ERA_FLOOR = "2026-07-28"
"""First protocol revision with per-request metadata and no handshake.

Versions are ISO dates, so a string compare orders them. Kept local rather
than importing mcp_types.version.MODERN_PROTOCOL_VERSIONS so the probe
still classifies a revision newer than the installed SDK knows about.
"""


class _ProtocolProbe(Middleware):
    """Logs which MCP protocol era each client is served on, to stderr
    (visible in Claude Desktop's logs/mcp-server-*.log).

    Purely observational, and the one instrument that tells us when a
    client moves to the stateless 2026-07-28 spec. It must not go quiet at
    exactly that moment, which is why the era line comes from `on_request`
    and not from `on_initialize`: modern clients never send `initialize`,
    so an initialize-only probe reports "no modern clients" identically
    whether the client is still legacy or the hook stopped firing.

    `request_context.protocol_version` and `session.client_params` are
    populated on every request in both eras (the SDK synthesises the
    params from per-request `_meta` on the modern era), so one hook covers
    both. Errors here must never break a request.
    """

    def __init__(self, sink=None):
        self._sink = sink if sink is not None else _log
        self._seen: set = set()

    def _write(self, message: str) -> None:
        """Send one line to the sink, swallowing sink failures.

        The probe is observational. A sink that raises (a closed stderr,
        say) must never be able to fail the request it is watching, and
        that includes the sink call inside an error handler.
        """
        try:
            self._sink(message)
        except Exception:
            pass

    def _emit_once(self, key: tuple, message: str) -> None:
        """Log `message` the first time `key` is seen. stdio means one
        client per process, so this is normally a single line per run."""
        if key in self._seen:
            return
        self._seen.add(key)
        self._write(message)

    def _request_context(self, context):
        fastmcp_context = getattr(context, "fastmcp_context", None)
        return getattr(fastmcp_context, "request_context", None)

    async def on_request(self, context, call_next):
        try:
            request_context = self._request_context(context)
            if request_context is not None:
                version = _first_attr(
                    request_context, "protocol_version", "protocolVersion",
                    default="?",
                )
                era = "modern" if version >= MODERN_ERA_FLOOR else "legacy"
                session = getattr(request_context, "session", None)
                params = getattr(session, "client_params", None)
                info = _first_attr(params, "client_info", "clientInfo")
                # On the legacy era the `initialize` request itself arrives
                # before the session records who the client is. Skip that one
                # rather than log "client=?/?": on_initialize reports the
                # details, and the next request carries the identity.
                if info is not None:
                    name = getattr(info, "name", "?")
                    info_version = getattr(info, "version", "?")
                    self._emit_once(
                        ("era", version, name, info_version),
                        f"serving protocolVersion={version} ({era} era) "
                        f"to client={name}/{info_version}",
                    )
        except Exception as exc:
            self._write(f"protocol probe (request) failed: {exc}")
        return await call_next(context)

    async def on_discover(self, context, call_next):
        """Modern-era capability probe. Absent on FastMCP 3.x, where the
        base class simply never calls it."""
        try:
            self._emit_once(("discover",), "client sent server/discover")
        except Exception as exc:
            self._write(f"protocol probe (discover) failed: {exc}")
        return await call_next(context)

    async def on_initialize(self, context, call_next):
        """Legacy handshake only. Modern clients never reach this."""
        try:
            params = getattr(context.message, "params", None)
            info = _first_attr(params, "client_info", "clientInfo")
            offered = _first_attr(
                params, "protocol_version", "protocolVersion", default="?"
            )
            self._write(
                f"client initialize: protocolVersion={offered} "
                f"client={getattr(info, 'name', '?')}/{getattr(info, 'version', '?')}"
            )
        except Exception as exc:
            self._write(f"protocol probe (initialize) failed: {exc}")
        result = await call_next(context)
        try:
            if result is not None:
                negotiated = _first_attr(
                    result, "protocol_version", "protocolVersion", default="?"
                )
                self._write(f"negotiated protocolVersion={negotiated}")
        except Exception as exc:
            self._write(f"protocol probe (result) failed: {exc}")
        return result


def create_server(root: str, include: list[str] | None = None,
                  exclude: list[str] | None = None,
                  background: bool = False) -> FastMCP:
    mcp = FastMCP("codetree", version=__version__, instructions=INSTRUCTIONS,
                  cache_ttl=CATALOG_CACHE_TTL_S, cache_scope="public")
    try:
        mcp.add_middleware(_ProtocolProbe())
        mcp.add_middleware(_CancelWatch())
    except Exception as exc:  # observational only - never block startup
        _log(f"protocol probe not installed: {exc}")
    root_path = Path(root)
    _t_start = time.perf_counter()
    _log(f"starting: root={root}"
         + (f" include={include}" if include else "")
         + (f" exclude={exclude}" if exclude else ""))

    def _require_valid_path(file_path: str | None) -> None:
        """Raise ToolError if file_path escapes the repo root.

        The raising form is for single-target tools, where a bad path means
        the whole call is wrong: raising flags the result `isError: true`,
        which is what tells the model to fix its argument and retry rather
        than read the message as an answer. Batch tools keep the returning
        `_validate_path` below, so one bad entry does not discard the
        results for the others.
        """
        if error := _validate_path(file_path):
            raise ToolError(error)

    def _validate_path(file_path: str | None, _root: Path = root_path) -> str | None:
        """Return an error string if file_path escapes the repo root, else None.

        Used by the batch tools for per-item reporting. Single-target tools
        use _require_valid_path.
        """
        if not file_path:
            return None  # Optional paths — let downstream handle None/empty
        # Reject absolute paths immediately (OS-specific safety before resolve)
        if Path(file_path).is_absolute():
            return f"Error: path '{file_path}' must be relative to the repo root — access denied"
        try:
            candidate = (_root / file_path).resolve()
            candidate.relative_to(_root.resolve())
            return None  # Within bounds
        except ValueError:
            return f"Error: path '{file_path}' is outside the repo root — access denied"

    # ── Startup state ─────────────────────────────────────────────────────
    # In background mode the MCP handshake is answered immediately while
    # indexing runs in a worker thread; every tool call waits on `ready`
    # via _ensure_ready() before touching indexer/graph state, bounded by
    # READY_TIMEOUT_S so a call that arrives mid-index answers with a retry
    # hint instead of holding the client's request open.
    indexer: Indexer | None = None
    graph_store = None
    graph_queries = None
    startup_error: str | None = None
    ready = threading.Event()

    def _startup():
        nonlocal indexer, graph_store, graph_queries, startup_error
        try:
            # Load cache
            cache = Cache(root)
            cache.load()

            # Build index, skipping unchanged files
            cached_mtimes = {
                k: v["mtime"] for k, v in (cache._data or {}).items()
            }
            indexer = Indexer(root, include=include, exclude=exclude)
            indexer.build(cached_mtimes=cached_mtimes)
            _log(f"indexed {len(indexer._index)} changed files "
                 f"in {time.perf_counter() - _t_start:.1f}s, building graph...")

            # Inject cached entries for unchanged files (skip ignored dirs)
            indexed = {str(f.relative_to(root_path)) for f in indexer.files}
            for rel_path, entry_data in (cache._data or {}).items():
                if indexer._should_skip(Path(rel_path)):
                    continue
                if not indexer._included(rel_path) or indexer._excluded(rel_path):
                    continue
                if rel_path not in indexed:
                    py_file = root_path / rel_path
                    if py_file.exists():
                        mtime = py_file.stat().st_mtime
                        if cache.is_valid(rel_path, mtime):
                            indexer.inject_cached(
                                rel_path=rel_path,
                                py_file=py_file,
                                source=py_file.read_bytes(),
                                skeleton=entry_data.get("skeleton", []),
                                mtime=mtime,
                            )

            # Rebuild definition index once after all injections (DATA-01, DATA-02, DATA-03 fix)
            indexer._rebuild_definitions()

            # Save updated cache
            for rel_path, file_entry in indexer._index.items():
                cache.set(rel_path, {
                    "mtime": file_entry.mtime,
                    "skeleton": file_entry.skeleton,
                })
            cache.save()

            # Build persistent graph
            from .graph.store import GraphStore
            from .graph.builder import GraphBuilder
            from .graph.queries import GraphQueries

            graph_store = GraphStore(root)
            graph_store.open()
            _register_store(root, graph_store)
            graph_builder = GraphBuilder(root, graph_store)
            _stats = graph_builder.build(indexer=indexer)
            graph_queries = GraphQueries(graph_store)
            _log(f"ready in {time.perf_counter() - _t_start:.1f}s: "
                 f"{len(indexer._index)} files, "
                 f"{_stats.get('files_indexed', 0)} reindexed / "
                 f"{_stats.get('files_skipped', 0)} unchanged, "
                 f"{_stats.get('symbols_created', 0)} symbols, "
                 f"{_stats.get('edges_created', 0)} edges")
        except Exception as e:
            startup_error = f"{type(e).__name__}: {e}"
            _log(f"startup FAILED: {startup_error}")
            if not background:
                raise  # synchronous callers get the original exception
        finally:
            ready.set()

    if background:
        threading.Thread(target=_startup, name="codetree-startup", daemon=True).start()
        _log("MCP handshake available; indexing continues in background")
    else:
        _startup()

    def _still_indexing() -> dict:
        """Retry signal for a call that arrived while indexing is running."""
        elapsed = time.perf_counter() - _t_start
        files = len(indexer._index) if indexer is not None else 0
        return {
            "status": "indexing",
            "retry": True,
            "detail": (
                f"codetree is still indexing this repository "
                f"({elapsed:.0f}s elapsed, {files} files so far). This is not "
                f"an error: call index_status to check progress, then retry."
            ),
        }

    def _ensure_ready() -> dict | None:
        """Wait for background indexing, bounded by READY_TIMEOUT_S.

        Returns None once the index is usable, otherwise a dict saying why
        not: `error` for a failed startup, `status`/`retry`/`detail` for
        indexing that is still running.
        """
        if not ready.is_set():
            _log("tool call waiting for indexing to finish...")
            if not ready.wait(READY_TIMEOUT_S):
                _log(f"tool call gave up after {READY_TIMEOUT_S}s; "
                     f"answering with a retry hint")
                return _still_indexing()
        if startup_error:
            return {"error": f"codetree startup failed: {startup_error}"}
        return None

    def _tool(*d_args, **d_kwargs):
        """Drop-in for mcp.tool() that gates calls on startup completion.

        Also defaults the read-only annotations. Every codeTree tool reads
        and never writes, so declaring it once here beats repeating it on
        23 decorators; a caller can still pass `annotations=` to override.
        Clients use these to decide what needs a human in the loop, which
        matters more now that a sessionless client can call a tool as its
        very first message.
        """
        d_kwargs.setdefault("annotations", READ_ONLY_TOOL)
        decorator = mcp.tool(*d_args, **d_kwargs)

        def decorate(fn):
            @functools.wraps(fn)
            def gated(*args, **kwargs):
                blocked = _ensure_ready()
                if blocked is not None:
                    if fn.__annotations__.get("return") is dict:
                        return blocked
                    return blocked.get("error") or blocked["detail"]
                try:
                    return fn(*args, **kwargs)
                except CancelledWork as stopped:
                    # The client is never told: a cancelled request is not
                    # answered. Returning rather than propagating keeps a
                    # traceback out of the server log.
                    _log(f"stopped cancelled work: {stopped}")
                    message = f"Cancelled: {stopped}"
                    if fn.__annotations__.get("return") is dict:
                        return {"status": "cancelled", "detail": message}
                    return message
            return decorator(gated)
        return decorate

    # ── Skeleton formatting helpers ──────────────────────────────────────────
    _TYPE_ABBREV = {
        "class": "cls", "struct": "str", "interface": "ifc",
        "trait": "trt", "enum": "enm", "type": "typ",
        "function": "fn", "method": "mth",
    }

    def _format_skeleton(skeleton, fmt="full", has_errors=False):
        if fmt == "compact":
            return _format_skeleton_compact(skeleton)
        return _format_skeleton_full(skeleton, has_errors)

    def _format_skeleton_full(skeleton, has_errors=False):
        lines = []
        if has_errors:
            lines.append("WARNING: File has syntax errors — skeleton may be incomplete\n")
        for item in skeleton:
            kind = item["type"]
            if kind in ("class", "struct", "interface", "trait", "enum", "type"):
                lines.append(f"{kind} {item['name']} → line {item['line']}")
            else:
                prefix = "  " if item["parent"] else ""
                parent_info = f" (in {item['parent']})" if item["parent"] else ""
                lines.append(f"{prefix}def {item['name']}{item['params']}{parent_info} → line {item['line']}")
            doc = item.get("doc", "")
            if doc:
                indent = "  " if item.get("parent") else ""
                extra = "  " if kind not in ("class", "struct", "interface", "trait", "enum", "type") else ""
                lines.append(f"{indent}{extra}\"{doc}\"")
        return "\n".join(lines)

    def _format_skeleton_compact(skeleton):
        lines = []
        for item in skeleton:
            kind = item["type"]
            abbrev = _TYPE_ABBREV.get(kind, kind[:3])
            name = item["name"]
            line = item["line"]
            doc = item.get("doc", "")
            doc_suffix = f" # {doc}" if doc else ""

            if kind in ("class", "struct", "interface", "trait", "enum", "type"):
                lines.append(f"{abbrev} {name}:{line}{doc_suffix}")
            elif item.get("parent"):
                # Method: dot prefix, strip param spaces
                params = item["params"].replace(", ", ",")
                lines.append(f".{name}{params}:{line}{doc_suffix}")
            else:
                # Top-level function
                params = item["params"].replace(", ", ",")
                lines.append(f"{abbrev} {name}{params}:{line}{doc_suffix}")
        return "\n".join(lines)

    @_tool()
    def get_file_skeleton(file_path: str, format: str = "full") -> str:
        """Get all classes and function signatures in a source file without their bodies.

        Args:
            file_path: path relative to the repo root (e.g., "src/main.py" or "calculator.py")
            format: "full" (default, verbose, includes syntax warnings) or "compact" (abbreviated, fewer tokens, no syntax warnings)
        """
        _require_valid_path(file_path)
        skeleton = indexer.get_skeleton(file_path)
        if not skeleton:
            raise ToolError(f"File not found or empty: {file_path}")

        entry = indexer.get_entry(file_path)
        has_errors = entry.has_errors if entry else False
        return _format_skeleton(skeleton, fmt=format, has_errors=has_errors)

    @_tool()
    def get_symbol(file_path: str, symbol_name: str) -> str:
        """Get the full source code of a specific function or class by name.

        Args:
            file_path: path relative to the repo root (e.g., "src/main.py" or "calculator.py")
            symbol_name: name of the function or class to retrieve
        """
        _require_valid_path(file_path)
        result = indexer.get_symbol(file_path, symbol_name)
        if result is None:
            raise ToolError(f"Symbol '{symbol_name}' not found in {file_path}")
        source, line = result
        return f"# {file_path}:{line}\n{source}"

    @_tool()
    def find_references(symbol_name: str) -> str:
        """Find all usages of a symbol across the entire repo.

        Args:
            symbol_name: name of the symbol to search for; results include
                file paths relative to the repo root (e.g., "src/main.py")
        """
        refs = indexer.find_references(symbol_name)
        if not refs:
            return f"No references found for '{symbol_name}'"
        lines = [f"References to '{symbol_name}':"]
        for ref in refs:
            lines.append(f"  {ref['file']}:{ref['line']}")
        return "\n".join(lines)

    @_tool()
    def get_call_graph(file_path: str, function_name: str) -> str:
        """Get what a function calls and what calls it across the repo.

        Args:
            file_path: path relative to the repo root (e.g., "src/main.py" or "calculator.py")
            function_name: name of the function to inspect

        Note:
            Callee names listed under "calls" can be located with
            find_references(symbol_name) to find where they are defined.
        """
        _require_valid_path(file_path)
        graph = indexer.get_call_graph(file_path, function_name)
        lines = [f"Call graph for '{function_name}':"]

        if graph["calls"]:
            lines.append(f"\n  {function_name} calls:")
            for c in graph["calls"]:
                lines.append(f"    → {c}")
        else:
            lines.append(f"\n  {function_name} calls: (nothing detected)")

        if graph["callers"]:
            lines.append(f"\n  {function_name} is called by:")
            for caller in graph["callers"]:
                lines.append(f"    ← {caller['file']}:{caller['line']}")
        else:
            lines.append(f"\n  {function_name} is called by: (no callers found)")

        return "\n".join(lines)

    @_tool()
    def get_imports(file_path: str) -> str:
        """Get import/use statements from a source file.

        Args:
            file_path: path relative to the repo root (e.g., "src/main.py" or "calculator.py")
        """
        _require_valid_path(file_path)
        entry = indexer.get_entry(file_path)
        if entry is None:
            raise ToolError(f"File not found: {file_path}")
        imports = entry.plugin.extract_imports(entry.source)
        if not imports:
            return f"No imports found in {file_path}"
        lines = [f"Imports in {file_path}:"]
        for imp in imports:
            lines.append(f"  {imp['line']}: {imp['text']}")
        return "\n".join(lines)

    @_tool()
    def get_skeletons(file_paths: list[str], format: str = "full") -> str:
        """Get skeletons for multiple files in one call.

        Args:
            file_paths: list of paths relative to the repo root
            format: "full" (default) or "compact" (abbreviated)
        """
        if not file_paths:
            return "No files requested."
        parts = []
        for fp in file_paths:
            parts.append(f"=== {fp} ===")
            if err := _validate_path(fp):
                parts.append(err)
                parts.append("")
                continue
            skeleton = indexer.get_skeleton(fp)
            if not skeleton:
                parts.append(f"File not found or empty: {fp}")
                parts.append("")
                continue
            entry = indexer.get_entry(fp)
            has_errors = entry.has_errors if entry else False
            parts.append(_format_skeleton(skeleton, fmt=format, has_errors=has_errors))
            parts.append("")
        return "\n".join(parts).rstrip()

    @_tool()
    def get_symbols(symbols: list[dict]) -> str:
        """Get the full source code of multiple symbols in one call.

        Args:
            symbols: list of {"file_path": "...", "symbol_name": "..."} dicts
        """
        if not symbols:
            return "No symbols requested."
        parts = []
        for item in symbols:
            fp = item.get("file_path", "")
            name = item.get("symbol_name", "")
            if err := _validate_path(fp):
                parts.append(f"=== {fp} ===")
                parts.append(err)
                parts.append("")
                continue
            result = indexer.get_symbol(fp, name)
            if result is None:
                parts.append(f"Symbol '{name}' not found in {fp}")
            else:
                source, line = result
                parts.append(f"# {fp}:{line}\n{source}")
        return "\n\n".join(parts)

    @_tool()
    def get_complexity(file_path: str, function_name: str) -> str:
        """Get cyclomatic complexity of a function.

        Args:
            file_path: path relative to the repo root (e.g., "src/main.py" or "calculator.py")
            function_name: name of the function to analyze
        """
        _require_valid_path(file_path)
        entry = indexer.get_entry(file_path)
        if entry is None:
            raise ToolError(f"File not found: {file_path}")
        result = entry.plugin.compute_complexity(entry.source, function_name)
        if result is None:
            raise ToolError(f"Function '{function_name}' not found in {file_path}")
        breakdown = result["breakdown"]
        line = f"Complexity of {function_name}() in {file_path}: {result['total']}"
        if breakdown:
            parts = [f"{k}: {v}" for k, v in sorted(breakdown.items())]
            line += f"\n  {', '.join(parts)}"
        return line

    @_tool()
    def find_dead_code(file_path: str | None = None) -> str:
        """Find symbols that are defined but never referenced elsewhere in the repo.

        Args:
            file_path: optional — if given, only check this file. Otherwise scans entire repo.
        """
        if file_path is not None:
            _require_valid_path(file_path)
        if file_path and indexer.get_entry(file_path) is None:
            raise ToolError(f"File not found: {file_path}")
        dead = indexer.find_dead_code(file_path=file_path)
        if not dead:
            scope = file_path if file_path else "the repo"
            return f"No dead code found in {scope}."
        by_file: dict[str, list] = {}
        for item in dead:
            by_file.setdefault(item["file"], []).append(item)
        lines = []
        for fp, items in sorted(by_file.items()):
            lines.append(f"Dead code in {fp}:")
            for item in items:
                parent = f"{item['parent']}." if item.get("parent") else ""
                lines.append(f"  {item['type']} {parent}{item['name']}() → line {item['line']}")
        total = len(dead)
        file_count = len(by_file)
        lines.append(f"\nSummary: {total} dead symbol{'s' if total != 1 else ''} across {file_count} file{'s' if file_count != 1 else ''}")
        return "\n".join(lines)

    @_tool()
    def get_blast_radius(file_path: str, symbol_name: str) -> str:
        """Find all functions transitively affected if a symbol is changed.

        Shows direct and indirect callers (what breaks) and dependencies (what it relies on).

        Args:
            file_path: path relative to the repo root
            symbol_name: name of the function/method to analyze
        """
        _require_valid_path(file_path)
        if indexer.get_entry(file_path) is None:
            raise ToolError(f"File not found: {file_path}")
        result = indexer.get_blast_radius(file_path, symbol_name)
        lines = [f"Blast radius for {symbol_name}() in {file_path}:"]

        callers = result["callers"]
        if callers:
            by_depth: dict[int, list] = {}
            for c in callers:
                by_depth.setdefault(c["depth"], []).append(c)
            for depth in sorted(by_depth):
                label = "Direct callers" if depth == 1 else f"Indirect callers (depth {depth})"
                lines.append(f"\n{label}:")
                for c in by_depth[depth]:
                    lines.append(f"  {c['file']}: {c['name']}() → line {c['line']}")
        else:
            lines.append("\nCallers: (none — no functions call this)")

        calls = result["calls"]
        if calls:
            lines.append("\nDependencies (what it calls):")
            for c in calls:
                lines.append(f"  {c['file']}: {c['name']}() → line {c['line']}")
        else:
            lines.append("\nDependencies: (none — leaf function)")

        total_affected = len(callers)
        affected_files = len(set(c["file"] for c in callers))
        lines.append(f"\nImpact summary: {total_affected} function{'s' if total_affected != 1 else ''} in {affected_files} file{'s' if affected_files != 1 else ''} may be affected")
        return "\n".join(lines)

    @_tool()
    def detect_clones(file_path: str | None = None, min_lines: int = 5) -> str:
        """Find duplicate or near-duplicate functions in the repo.

        Detects Type 1 (exact copies) and Type 2 (copies with renamed variables).

        Args:
            file_path: optional — if given, find clones of functions in this file.
            min_lines: minimum function line count to consider (default 5).
        """
        if file_path is not None:
            _require_valid_path(file_path)
        clones = indexer.detect_clones(file_path=file_path, min_lines=min_lines,
                                       should_stop=_cancel_check())
        if not clones:
            scope = file_path if file_path else "the repo"
            return f"No clones found in {scope} (min_lines={min_lines})."
        lines = []
        for i, group in enumerate(clones, 1):
            count = len(group["functions"])
            lc = group["line_count"]
            lines.append(f"Clone group {i} ({count} functions, {lc} lines each):")
            for fn in group["functions"]:
                lines.append(f"  {fn['file']}: {fn['name']}() → line {fn['line']}")
        total_groups = len(clones)
        total_fns = sum(len(g["functions"]) for g in clones)
        lines.append(f"\nSummary: {total_groups} clone group{'s' if total_groups != 1 else ''}, {total_fns} functions")
        return "\n".join(lines)

    @_tool()
    def search_symbols(query: str | None = None, type: str | None = None,
                       parent: str | None = None, has_doc: bool | None = None,
                       min_complexity: int | None = None,
                       language: str | None = None,
                       format: str = "full") -> str:
        """Search for symbols across the repo with flexible filters.

        All parameters optional — combine for powerful filtering.

        Args:
            query: case-insensitive substring match on symbol name
            type: exact match on type (function, class, method, struct, etc.)
            parent: case-insensitive substring match on parent class name
            has_doc: True = only symbols with doc, False = only without
            min_complexity: minimum cyclomatic complexity
            language: filter by file extension without dot (e.g., "py", "js", "go")
            format: "full" (default) or "compact" (abbreviated)
        """
        results = indexer.search_symbols(
            query=query, type=type, parent=parent,
            has_doc=has_doc, min_complexity=min_complexity, language=language,
        )
        if not results:
            filters = []
            if query: filters.append(f'query="{query}"')
            if type: filters.append(f'type="{type}"')
            if parent: filters.append(f'parent="{parent}"')
            if has_doc is not None: filters.append(f'has_doc={has_doc}')
            if min_complexity: filters.append(f'min_complexity={min_complexity}')
            if language: filters.append(f'language="{language}"')
            return f"No symbols found matching {', '.join(filters) if filters else 'criteria'}."

        if format == "compact":
            lines = []
            for r in results:
                doc_suffix = f" # {r['doc']}" if r["doc"] else ""
                if r["parent"]:
                    params = r.get("params", "").replace(", ", ",")
                    lines.append(f"{r['file']}:.{r['name']}{params}:{r['line']}{doc_suffix}")
                else:
                    abbrev = _TYPE_ABBREV.get(r["type"], r["type"][:3])
                    lines.append(f"{r['file']}:{abbrev} {r['name']}:{r['line']}{doc_suffix}")
            lines.append(f"\n{len(results)} results")
            return "\n".join(lines)

        lines = ["Search results:"]
        for r in results:
            parent_info = f" (in {r['parent']})" if r["parent"] else ""
            lines.append(f"  {r['file']}: {r['type']} {r['name']}{parent_info} → line {r['line']}")
            if r["doc"]:
                lines.append(f"    \"{r['doc']}\"")
        lines.append(f"\nFound {len(results)} symbol{'s' if len(results) != 1 else ''}")
        return "\n".join(lines)

    @_tool()
    def find_tests(file_path: str, symbol_name: str) -> str:
        """Find test functions associated with a symbol.

        Searches by naming convention (test_<name>), direct reference,
        and file convention (test_<module>). Results ranked by confidence.

        Args:
            file_path: path relative to the repo root
            symbol_name: name of the function/class to find tests for
        """
        _require_valid_path(file_path)
        if indexer.get_entry(file_path) is None:
            raise ToolError(f"File not found: {file_path}")
        tests = indexer.find_tests(file_path, symbol_name)
        if not tests:
            return f"No tests found for '{symbol_name}' in {file_path}."
        lines = [f"Tests for {symbol_name}() in {file_path}:"]
        for t in tests:
            lines.append(f"  {t['file']}: {t['name']}() → line {t['line']}  ({t['reason']})")
        lines.append(f"\nFound {len(tests)} test{'s' if len(tests) != 1 else ''}")
        return "\n".join(lines)

    # ── Graph-backed onboarding tools ────────────────────────────────────────

    # Deliberately NOT gated via _tool(): this is the readiness probe.
    # While startup indexing runs in the background, every other tool
    # wait; agents can poll index_status to know when the server is
    # ready without waiting.
    @mcp.tool(annotations=READ_ONLY_TOOL)
    def index_status() -> dict:
        """Report indexing status and graph stats.

        Never waits: while startup indexing is still running it returns
        {"status": "indexing"} immediately. Other tools wait for the index
        for a bounded time and then answer with a retry hint of their own,
        so a slow first index never hangs a request. Once this returns
        {"status": "ready"}, all tools answer without delay.
        """
        if not ready.is_set():
            return {
                "graph_exists": False,
                "status": "indexing",
                "detail": ("startup indexing in progress; other tools wait "
                           "briefly, then ask you to retry"),
            }
        if startup_error:
            return {
                "graph_exists": False,
                "status": "failed",
                "error": f"codetree startup failed: {startup_error}",
            }
        stats = graph_store.stats()
        last = graph_store.get_meta("last_indexed_at")
        return {
            "graph_exists": True,
            "status": "ready",
            **stats,
            "last_indexed_at": last,
        }

    @_tool()
    def get_repository_map(max_items: int = 5) -> dict:
        """Get a compact overview of the repository for onboarding.

        Returns languages, entry points, hotspots, recommended start_here symbols,
        and stats — everything an agent needs to orient in an unfamiliar repo.

        Args:
            max_items: maximum items per section (default 5)
        """
        return graph_queries.repository_map(max_items=max_items)

    @_tool()
    def resolve_symbol(query: str, kind: str | None = None,
                       path_hint: str | None = None, limit: int = 10) -> dict:
        """Disambiguate a short symbol name into ranked qualified matches.

        Resolves ambiguous names like 'add' to specific qualified symbols
        ranked by relevance (path match, non-test preference, centrality).

        Args:
            query: symbol name to resolve
            kind: filter by type (function, class, method, etc.)
            path_hint: prefer results from files matching this path
            limit: max results (default 10)
        """
        results = graph_queries.resolve_symbol(
            query, kind=kind,
            path_hint=_norm_rel(path_hint) if path_hint else None, limit=limit)
        return {
            "query": query,
            "matches": [
                {
                    "qualified_name": r.qualified_name,
                    "name": r.name,
                    "kind": r.kind,
                    "file": r.file_path,
                    "line": r.start_line,
                    "is_test": r.is_test,
                }
                for r in results
            ],
        }

    @_tool()
    def search_graph(query: str | None = None, kind: str | None = None,
                     file_pattern: str | None = None, relationship: str | None = None,
                     direction: str | None = None, min_degree: int | None = None,
                     max_degree: int | None = None, limit: int = 10, offset: int = 0) -> dict:
        """Search the code graph with flexible filters and pagination.

        Args:
            query: case-insensitive substring match on symbol name
            kind: exact type filter (function, class, method, struct, etc.)
            file_pattern: substring match on file path
            relationship: edge type filter (CALLS, IMPORTS, CONTAINS)
            direction: "inbound" or "outbound" (used with relationship)
            min_degree: minimum total connections
            max_degree: maximum total connections (0 = isolated/dead code)
            limit: max results per page (default 10)
            offset: pagination offset (default 0)
        """
        return graph_queries.search_graph(
            query=query, kind=kind,
            file_pattern=_norm_rel(file_pattern) if file_pattern else None,
            relationship=relationship, direction=direction,
            min_degree=min_degree, max_degree=max_degree,
            limit=limit, offset=offset,
        )

    @_tool()
    def get_change_impact(symbol_query: str | None = None,
                          diff_scope: str | None = None, depth: int = 3) -> dict:
        """Analyze impact of a change — by explicit symbol or git diff.

        Shows direct/transitive callers with risk classification and affected tests.

        Args:
            symbol_query: symbol name to analyze (e.g., "add")
            diff_scope: "working" (uncommitted), "staged", or "HEAD~1" for git-based analysis
            depth: max hop depth (default 3)
        """
        return graph_queries.change_impact(
            symbol_query=symbol_query,
            diff_scope=diff_scope,
            root=root,
            depth=depth,
            should_stop=_cancel_check(),
        )

    # ── Dataflow & taint analysis ────────────────────────────────────────────

    @_tool()
    def analyze_dataflow(file_path: str, function_name: str,
                         mode: str = "flow", depth: int = 3) -> dict:
        """Analyze variable dataflow and security taint paths in a function.

        Args:
            file_path: path relative to the repo root
            function_name: name of the function to analyze
            mode: "flow" (variable dataflow), "taint" (source→sink taint paths),
                  or "cross_taint" (cross-function taint tracing)
            depth: max cross-function depth for cross_taint mode (default 3)
        """
        from .graph.dataflow import extract_dataflow, extract_taint_paths, extract_cross_function_taint

        _require_valid_path(file_path)

        if mode == "cross_taint":
            if indexer.get_entry(file_path) is None:
                raise ToolError(f"File not found: {file_path}")
            return extract_cross_function_taint(indexer, _norm_rel(file_path), function_name, depth=depth)

        entry = indexer.get_entry(file_path)
        if entry is None:
            raise ToolError(f"File not found: {file_path}")

        if mode == "taint":
            result = extract_taint_paths(entry.plugin, entry.source, function_name)
        else:
            result = extract_dataflow(entry.plugin, entry.source, function_name)

        if result is None:
            raise ToolError(f"Function '{function_name}' not found in {file_path}")
        return result

    @_tool()
    def find_hot_paths(top_n: int = 10) -> str:
        """Find high-leverage optimization targets by combining complexity and call frequency.

        Returns functions ranked by hot_score = complexity * inbound_call_count.
        Functions with high scores are called often AND complex — prime optimization targets.

        Args:
            top_n: max results to return (default 10)
        """
        results = graph_queries.find_hot_paths(indexer, top_n=top_n,
                                               should_stop=_cancel_check())
        if not results:
            return "No hot paths found (no functions with both callers and complexity)."
        lines = ["Hot path analysis (complexity × call frequency):"]
        for i, r in enumerate(results, 1):
            lines.append(
                f"  {i}. {r['file']}: {r['name']}() → line {r['line']}  "
                f"(score={r['hot_score']}, complexity={r['complexity']}, calls={r['inbound_calls']})"
            )
        lines.append(f"\nTop {len(results)} optimization targets")
        return "\n".join(lines)

    @_tool()
    def get_dependency_graph(file_path: str | None = None,
                              format: str = "mermaid") -> str:
        """Get the file dependency graph as Mermaid syntax or a list.

        Shows which files import which other files, useful for understanding
        module structure and identifying circular dependencies.

        Args:
            file_path: optional — show only dependencies involving this file
            format: "mermaid" (default, Mermaid.js flowchart) or "list"
        """
        if file_path is not None:
            _require_valid_path(file_path)
            file_path = _norm_rel(file_path)
        result = graph_queries.get_dependency_graph(file_path=file_path, format=format)
        summary = f"\n\n{result['nodes']} files, {result['edges']} import edges"
        return result["content"] + summary

    @_tool()
    def git_history(mode: str = "blame", file_path: str | None = None,
                    top_n: int = 20, since: str | None = None,
                    min_commits: int = 3) -> str:
        """Analyze git history: blame, churn, or change coupling.

        Args:
            mode: "blame" (per-line attribution), "churn" (most-changed files),
                  or "coupling" (files that change together)
            file_path: required for blame, optional filter for coupling
            top_n: max results for churn/coupling (default 20)
            since: date filter for churn (e.g., "6 months ago")
            min_commits: minimum co-change count for coupling (default 3)
        """
        from .graph.git_analysis import get_blame as _get_blame
        from .graph.git_analysis import get_churn as _get_churn
        from .graph.git_analysis import get_change_coupling as _get_change_coupling

        if file_path is not None:
            _require_valid_path(file_path)
            file_path = _norm_rel(file_path)

        if mode == "blame":
            if not file_path:
                return "file_path is required for blame mode."
            result = _get_blame(root, file_path)
            if not result["lines"]:
                return f"No blame data for {file_path} (file not in git or no commits)."
            lines = [f"Blame for {file_path}:"]
            lines.append(f"\nAuthors:")
            for author, count in result["summary"]["authors"].items():
                lines.append(f"  {author}: {count} lines")
            lines.append(f"\nTotal: {result['summary']['total_lines']} lines")
            return "\n".join(lines)

        elif mode == "churn":
            results = _get_churn(root, top_n=top_n, since=since)
            if not results:
                return "No churn data found (no git history or no matching files)."
            lines = ["File churn (most changed files):"]
            for i, r in enumerate(results, 1):
                lines.append(
                    f"  {i}. {r['file']}  ({r['commits']} commits, "
                    f"+{r['additions']}/-{r['deletions']})"
                )
            lines.append(f"\nTop {len(results)} most-changed files")
            return "\n".join(lines)

        elif mode == "coupling":
            results = _get_change_coupling(root, file_path=file_path, top_n=top_n, min_commits=min_commits)
            if not results:
                return "No change coupling found (not enough co-changing files)."
            lines = ["Change coupling (files that change together):"]
            for r in results:
                lines.append(
                    f"  {r['file_a']} ↔ {r['file_b']}  "
                    f"({r['co_commits']} co-commits, coupling={r['coupling_ratio']})"
                )
            lines.append(f"\n{len(results)} coupled file pairs")
            return "\n".join(lines)

        else:
            return f"Unknown mode '{mode}'. Use 'blame', 'churn', or 'coupling'."

    @_tool()
    def suggest_docs(file_path: str | None = None,
                     symbol_name: str | None = None) -> str:
        """Find undocumented functions and assemble context for writing docs.

        Args:
            file_path: optional — scope to a specific file
            symbol_name: optional — scope to a specific symbol name
        """
        if file_path is not None:
            _require_valid_path(file_path)
            file_path = _norm_rel(file_path)
        results = graph_queries.suggest_docs(indexer, file_path=file_path, symbol_name=symbol_name)
        if not results:
            return "No undocumented functions found."
        lines = ["Undocumented functions needing docs:"]
        for r in results:
            parent_str = f" (in {r['parent']})" if r.get("parent") else ""
            lines.append(f"\n  {r['file']}:{r['line']} — {r['name']}({r['params']}){parent_str}")
            if r["callees"]:
                lines.append(f"    Calls: {', '.join(r['callees'])}")
            if r["callers"]:
                lines.append(f"    Called by: {', '.join(r['callers'])}")
            if r["variables"]:
                var_strs = [f"{v['name']}: {v['type']}" if v['type'] else v['name'] for v in r["variables"]]
                lines.append(f"    Variables: {', '.join(var_strs)}")
        lines.append(f"\n{len(results)} undocumented functions found")
        return "\n".join(lines)

    return mcp


def run(root: str, include: list[str] | None = None,
        exclude: list[str] | None = None):
    # background=True: answer the MCP initialize handshake immediately so
    # clients (Claude Desktop allows ~60s) never time out on large repos;
    # tool calls wait for the index, bounded, then ask the caller to retry.
    mcp = create_server(root, include=include, exclude=exclude, background=True)
    # show_banner=False: FastMCP's ASCII banner is ~1.2KB of stderr on every
    # start, and stderr is where Claude Desktop keeps the server log we read
    # protocol-probe lines out of. Legal on stdio, just noise.
    mcp.run(show_banner=False)
