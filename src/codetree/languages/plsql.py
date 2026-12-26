"""Oracle PL/SQL language plugin backed by njank/tree-sitter-plsql.

Covers packages (spec + body), standalone procedures/functions, object
types (spec + body incl. constructors and member routines), triggers,
cursors and package-level type definitions.

Identifier matching is CASE-INSENSITIVE, for quoted identifiers too, and the quotes are not part of a name. References are name-based candidates. Calls are resolved by package prefix, scope and declared types (see plsql_calls.py); overloading, synonyms and dynamic SQL are not.
"""

import re
from bisect import bisect_right
from collections import ChainMap, defaultdict
from functools import wraps

from tree_sitter import Language, Parser, Query
import tree_sitter_plsql as tsplsql

from .base import LanguagePlugin, _matches, _query
from .plsql_calls import PARAMETERS, UNKNOWN, Call, PlsqlCallResolver, Type, name_key
from .plsql_docs import HEADER_MARK, describe

_LANGUAGE = Language(tsplsql.language())
_PARSER = Parser(_LANGUAGE)


def _for_last(function):
    """Keep the result for the last argument.

    The extraction methods are called once per routine with the same source (FileEntry.source). Parsing it again each time makes the server start quadratic in routines per file, minutes for a large package body.
    """
    last = (None, None)

    @wraps(function)
    def cached(argument):
        nonlocal last
        known = last  # another thread can replace it at any time
        if known[0] is not argument:
            known = last = (argument, function(argument))
        return known[1]

    return cached


@_for_last
def _parse(source: bytes):
    return _PARSER.parse(source)


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _name(identifier) -> str:
    return _text(identifier).strip('"')


def _squash(s: str) -> str:
    """Collapse runs of whitespace (multi-line parameter lists -> one line)."""
    return re.sub(r"\s+", " ", s).strip()


# Node types that act as symbol CONTAINERS. Used to attribute a `parent` to
# nested routines by walking up the tree.
_CONTAINER_TYPES = {
    "create_package": "package_name",
    "create_package_body": "package_name",
    "create_type_body": "type_name",
    "create_procedure": "prc_name",
    "create_function": "fnc_name",
    "procedure_definition": "prc_name",
    "function_definition": "fnc_name",
}

# Definition queries: (query, capture kind). `@name` = identifier, `@def` =
# whole definition node, optional `@params` = parameter list node.
# Node/field names verified against src/node-types.json of the grammar.
_DEF_QUERIES: list[tuple[str, str]] = [
    ("(create_package package_name: (identifier) @name) @def", "class"),
    ("(create_package_body package_name: (identifier) @name) @def", "class"),
    ("(create_type (plsql_type_source type_name: (identifier) @name)) @def", "class"),
    ("(create_type_body type_name: (identifier) @name) @def", "class"),
    ("(create_trigger trigger_name: (identifier) @name) @def", "function"),
    (
        "(create_procedure prc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(create_function fnc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(procedure_definition prc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(function_definition fnc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(procedure_declaration prc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(function_declaration fnc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(element_spec_procedure_spec prc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(element_spec_function_spec fnc_name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    (
        "(constructor_definition_in_body name: (identifier) @name (parameter_declaration)? @params) @def",
        "function",
    ),
    ("(cursor_definition (identifier) @name) @def", "type"),
    ("(type_definition_record (identifier) @name) @def", "type"),
    ("(type_definition_collection (identifier) @name) @def", "type"),
    ("(type_definition_sub subtype_name: (identifier) @name) @def", "type"),
]

# Compile ONCE, and as a SINGLE multi-pattern query: one cursor traversal
# per tree instead of 18. Separate per-pattern traversals made cold indexing
# of large repos take minutes (QueryCursor.matches dominated the profile).
# Pattern index of a match maps back to its kind via _DEF_KINDS.
_DEF_QUERY = Query(_LANGUAGE, "\n".join(q for q, _kind in _DEF_QUERIES))
_DEF_KINDS: list[str] = [kind for _q, kind in _DEF_QUERIES]
_CHAINS_QUERY = Query(_LANGUAGE, "[(ref_call) (referenced_element)] @chain")
_LOCALS_QUERY = Query(_LANGUAGE, "(item_declaration (identifier) @name) @decl")
_PARAMS_QUERY = Query(
    _LANGUAGE, "(parameter_declaration_element (identifier) @name) @decl"
)
_COMMENT_QUERY = Query(_LANGUAGE, "[(comment_sl) (comment_ml)] @comment")

# Definition-node types that themselves hold executable code, for
# extract_calls_in_function / complexity / variables.
_ROUTINE_TYPES = (
    "procedure_definition",
    "function_definition",
    "create_procedure",
    "create_function",
    "create_trigger",
    "constructor_definition_in_body",
)
_SQL_TYPES = ("sql_statement_select", "sql_statement_insert", "sql_statement_update", "sql_statement_delete", "sql_statement_merge", "scalar_subquery")

# Everything that has names of its own: variables, parameters, columns, table aliases.
_SCOPE_TYPES = (
    *_ROUTINE_TYPES,
    *_SQL_TYPES,
    "create_package",
    "create_package_body",
    "create_type",
    "create_type_body",
    "procedure_declaration",
    "function_declaration",
    "element_spec_procedure_spec",
    "element_spec_function_spec",
    "element_spec_constructor_spec",
    "cursor_definition",
    "plsql_block",
    "for_loop_statement",
)
_DECLARATION_TYPES = (
    "item_declaration",
    "parameter_declaration_element",
    "cursor_declaration_parameter",
    "iterator",
    "type_definition_record",
    "type_definition_collection",
    "type_definition_sub",
    "cursor_definition",
)
_ALIAS_PARENTS = ("table_list_element", "join_clause", "sql_statement_update", "sql_statement_delete", "sql_statement_merge")
_NAMES_QUERY = Query(
    _LANGUAGE,
    f"[{' '.join(f'({t})' for t in _SCOPE_TYPES)}] @scope "
    f"[{' '.join(f'({t} (identifier) @name)' for t in _DECLARATION_TYPES)}] @declaration "
    f"[{' '.join(f'({t} (identifier) @alias)' for t in _ALIAS_PARENTS)}]",
)

# How the types that Oracle supplies begin, if they have methods.
_ORACLE_OBJECTS = ("kw_sys", "kw_xmltype", "kw_uritype", "kw_json", "kw_sdo")

# Names below these are declared, assigned or part of a longer chain, not used.
_NO_CHAIN_PARENTS = {"datatype", "ref_call", "assignment_statement", "referenced_element_repeat"}


def _container_name(node) -> str | None:
    """Name of `node` if it is a container of symbols, else None."""
    field = _CONTAINER_TYPES.get(node.type)
    if node.type == "create_type":  # its name lives in plsql_type_source
        node = next((c for c in node.children if c.type == "plsql_type_source"), None)
        field = "type_name"
    name_node = node.child_by_field_name(field) if node is not None and field else None
    return _name(name_node) if name_node is not None else None


def _enclosing_parent(node) -> str | None:
    """Name of the nearest enclosing container ABOVE `node` (or None)."""
    cur = node.parent
    while cur is not None:
        name = _container_name(cur)
        if name is not None:
            return name
        cur = cur.parent
    return None


def _parameters(node) -> str:
    """A parameter list on one line, without the comments in it."""
    text = node.text
    if b"--" in text or b"/*" in text:
        for _, match in reversed(_matches(_COMMENT_QUERY, node)):
            comment = match["comment"]
            text = text[: comment.start_byte - node.start_byte] + b" " + text[comment.end_byte - node.start_byte :]
    return _squash(text.decode("utf-8", errors="replace"))


_COMMENTS = ("comment_sl", "comment_ml")
_WITH_HEADER = ("create_package", "create_package_body", "create_type", "create_type_body")


def _comments_above(node) -> list[list]:
    """Comments directly above a node, the closest first. Neighbouring `--` lines are one comment, and one behind code belongs to that code."""
    found: list[list] = []
    comment = node.prev_named_sibling
    while comment is not None and comment.type in _COMMENTS:
        before = comment.prev_named_sibling
        if before is not None and before.type not in _COMMENTS and before.end_point[0] == comment.start_point[0]:
            break
        if found and comment.end_point[0] + 1 < found[-1][0].start_point[0]:
            break
        if found and comment.type == found[-1][0].type == "comment_sl":
            found[-1].insert(0, comment)
        else:
            found.append([comment])
        comment = before
    return found


def _is_header(comment) -> bool:
    """Whether a comment inside a package or type is about all of it, not about the member below."""
    if HEADER_MARK.search(_text(comment)):
        return True
    before, after = comment.prev_sibling, comment.next_named_sibling
    at_start = before is not None and (before.type == "(" or before.type.startswith("kw_"))
    return at_start and comment.type == "comment_ml" and (
        after is None
        or after.type in (*_COMMENTS, "item_declaration", "exception_declaration")
        or after.start_point[0] > comment.end_point[0] + 1
    )


def _comment_text(comment) -> str:
    """Old files can have umlauts in another encoding."""
    try:
        return comment.text.decode()
    except UnicodeDecodeError:
        return comment.text.decode("cp1252", errors="replace")


def _doc(definition, name: str) -> str:
    """What the closest comment that says something about a definition says about it."""
    if definition.type in _WITH_HEADER:
        first = _child(_child(definition, "plsql_type_source") or definition, *_COMMENTS)
        comments = _comments_above(definition) + ([[first]] if first is not None and _is_header(first) else [])
    else:
        # In a type the comment is above `member function ...`, which contains the definition.
        parent = definition.parent
        node = parent if parent is not None and parent.type.startswith("element_spec_") else definition
        comments = [comment for comment in _comments_above(node) if not _is_header(comment[0])]
    return next(filter(None, (describe("\n".join(map(_comment_text, comment)), name) for comment in comments)), "")


class PlsqlPlugin(LanguagePlugin):
    extensions = (".pks", ".pkb", ".prc", ".fct", ".tps", ".tpb", ".trg")

    def _get_parser(self):
        return _PARSER

    # -- skeleton ---------------------------------------------------------

    def extract_skeleton(self, source: bytes) -> list[dict]:
        tree = _parse(source)
        scopes = _scopes(tree)
        results = []
        for pattern_idx, m in _matches(_DEF_QUERY, tree.root_node):
            kind = _DEF_KINDS[pattern_idx]
            name_node = m["name"]
            def_node = m["def"]
            parent = _enclosing_parent(def_node)
            sym_type = kind
            if kind == "function" and parent is not None:
                sym_type = "method"
            params = ""
            if "params" in m and m["params"] is not None:
                p = m["params"]
                # guard: the optional capture must belong to THIS def
                if p.start_byte >= def_node.start_byte and p.end_byte <= def_node.end_byte:
                    params = _parameters(p)
            item = {
                "type": sym_type,
                "name": _name(name_node),
                "line": name_node.start_point[0] + 1,
                "parent": parent,
                "params": params,
                "doc": _doc(def_node, _name(name_node)),
            }
            value_type = scopes.value_type(def_node)
            if value_type:
                item["value_type"] = value_type
            supertype = _supertype(def_node)
            if supertype:
                item["supertype"] = supertype
            results.append(item)
        # de-duplicate (name, line) -- e.g. nothing expected, but keep parity
        # with other plugins -- and sort by position.
        seen = set()
        unique = []
        for item in sorted(results, key=lambda x: (x["line"], name_key(x["name"]))):
            key = (name_key(item["name"]), item["line"])
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        return unique

    def name_key(self, name: str) -> str:
        return name_key(name)

    # -- symbol source ----------------------------------------------------

    @staticmethod
    @_for_last
    def _def_index(tree) -> dict[str, list]:
        """Name key -> definition nodes, built ONCE per tree.

        Running the definition query costs ~0.4s on a large package
        body; doing that per routine lookup dominated startup time.
        """
        index: dict[str, list] = {}
        for _idx, m in _matches(_DEF_QUERY, tree.root_node):
            index.setdefault(name_key(_text(m["name"])), []).append(m["def"])
        return index

    def _find_def_nodes(self, tree, name: str) -> list:
        """All definition nodes whose declared name matches (case-insensitive).

        Ordered: code-bearing definitions first, then declarations/types.
        """
        hits = list(self._def_index(tree).get(name_key(name), []))
        hits.sort(key=lambda n: (0 if n.type in _ROUTINE_TYPES else 1, n.start_byte))
        return hits

    def extract_symbol_source(self, source: bytes, name: str) -> tuple[str, int] | None:
        tree = _parse(source)
        nodes = self._find_def_nodes(tree, name)
        if not nodes:
            return None
        node = nodes[0]
        text = source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
        return text, node.start_point[0] + 1

    # -- calls -------------------------------------------------------------

    @staticmethod
    @_for_last
    def _calls_index(tree) -> dict[int, set[Call]]:
        """Routine def-node id -> its calls, built ONCE per tree.

        One query pass over the whole tree; each call is attributed to ALL
        enclosing routines, so that a routine also shows what its nested
        routines call. Running a separate cursor per routine (thousands per
        package body) dominated the cold-index profile.
        """
        scopes = _scopes(tree)
        own_routines = {name for name, nodes in PlsqlPlugin._def_index(tree).items() if any(n.type in _ROUTINE_TYPES for n in nodes)}
        index: dict[int, set[Call]] = {}
        for _idx, m in _matches(_CHAINS_QUERY, tree.root_node):
            node = m["chain"]
            if node.parent.type in _NO_CHAIN_PARENTS:
                continue
            scope = scopes.at(node)
            if scope.routines:
                call = scopes.call(node, scope, own_routines)
                if call is not None:
                    for node_id in scope.routines:
                        index.setdefault(node_id, set()).add(call)
        return index

    def _calls_in(self, source: bytes, fn_name: str, parent: str | None = None) -> set[Call]:
        """Calls of all routines with this name, or only of those inside `parent`."""
        tree = _parse(source)
        index = self._calls_index(tree)
        calls: set[Call] = set()
        for node in self._find_def_nodes(tree, fn_name):
            if node.type in _ROUTINE_TYPES and (parent is None or name_key(_enclosing_parent(node) or "") == name_key(parent)):
                calls |= index.get(node.id, set())
        return calls

    def extract_calls_in_function(self, source: bytes, fn_name: str) -> list[str]:
        spellings = {name for call in self._calls_in(source, fn_name) for name, after in zip(call.steps, call.steps[1:]) if after == PARAMETERS != name}
        names: dict[str, str] = {}
        for name in sorted(spellings, key=lambda s: (s.islower() or s.isupper(), s)):
            names.setdefault(name_key(name), name)
        return [names[key] for key in sorted(names)]

    def raw_calls(self, source: bytes, item: dict) -> list:
        """[type of the variable in front, enclosing names, chains] for the calls that share the first two; chains are joined by dots."""
        chains = defaultdict(list)
        for call in self._calls_in(source, item["name"], item["parent"]):
            chains[(call.type, call.scope)].append(".".join(call.steps))
        return [[type_, list(scope), sorted(calls)] for (type_, scope), calls in sorted(chains.items(), key=str)]

    def call_resolver(self, files: dict) -> PlsqlCallResolver:
        return PlsqlCallResolver(files)

    # -- usages -------------------------------------------------------------

    def extract_symbol_usages(self, source: bytes, name: str) -> list[dict]:
        tree = _parse(source)
        pattern = f'(?i)^"?{re.escape(name_key(name))}"?$'.replace("\\", r"\\").replace('"', r'\"')
        # Memoized (upstream's base._query): this pattern interpolates a name,
        # so it compiled afresh on every call.
        q = _query(_LANGUAGE, f'((identifier) @id (#match? @id "{pattern}"))')
        out = []
        for _, m in _matches(q, tree.root_node):
            n = m["id"]
            out.append({"line": n.start_point[0] + 1, "col": n.start_point[1]})
        out.sort(key=lambda u: (u["line"], u["col"]))
        return out

    # -- imports ------------------------------------------------------------

    def extract_imports(self, source: bytes) -> list[dict]:
        # PL/SQL has no import statements; package references are resolved
        # by the database. Cross-package usage shows up via references.
        return []

    # -- syntax -------------------------------------------------------------

    def check_syntax(self, source: bytes) -> bool:
        return _parse(source).root_node.has_error

    # -- complexity (optional) ----------------------------------------------

    _BRANCH_NODES = {
        "if_statement": "if",
        "kw_elsif": "elsif",
        "basic_loop_statement": "loop",
        "for_loop_statement": "for",
        "while_loop_statement": "while",
        "forall_statement": "forall",
        "case_statement": "case",
        "expression_base_case_search": "case_expr",
        "expression_base_case_simple": "case_expr",
        "exception_handler": "when(exception)",
    }

    def compute_complexity(self, source: bytes, fn_name: str) -> dict | None:
        tree = _parse(source)
        nodes = [n for n in self._find_def_nodes(tree, fn_name) if n.type in _ROUTINE_TYPES]
        if not nodes:
            return None
        breakdown: dict[str, int] = {}

        def walk(n):
            label = self._BRANCH_NODES.get(n.type)
            if label:
                breakdown[label] = breakdown.get(label, 0) + 1
            for c in n.children:
                walk(c)

        for node in nodes:
            walk(node)
        return {"total": 1 + sum(breakdown.values()), "breakdown": breakdown}

    # -- variables (optional) -------------------------------------------------

    def extract_variables(self, source: bytes, fn_name: str) -> list[dict]:
        tree = _parse(source)
        nodes = [n for n in self._find_def_nodes(tree, fn_name) if n.type in _ROUTINE_TYPES]
        if not nodes:
            return []
        out = []
        for node in nodes:
            for query, kind in ((_LOCALS_QUERY, "local"), (_PARAMS_QUERY, "parameter")):
                for _, m in _matches(query, node):
                    decl = m["decl"]
                    # declarations of NESTED routines belong to those routines.
                    # NB: compare node ids -- tree-sitter creates fresh Node
                    # wrappers on every traversal, so `is` never matches.
                    enclosing = _enclosing_routine(decl)
                    if enclosing is None or enclosing.id != node.id:
                        continue
                    name_node = m["name"]
                    type_text = _squash(
                        source[name_node.end_byte : decl.end_byte].decode(
                            "utf-8", errors="replace"
                        )
                    ).rstrip(";,").strip()
                    out.append(
                        {
                            "name": _text(name_node),
                            "line": name_node.start_point[0] + 1,
                            "type": type_text,
                            "kind": kind,
                        }
                    )
        out.sort(key=lambda v: v["line"])
        return out


def _enclosing_routine(node):
    """Nearest ancestor that is a code-bearing routine definition."""
    cur = node.parent
    while cur is not None:
        if cur.type in _ROUTINE_TYPES:
            return cur
        cur = cur.parent
    return None


def _child(node, *types):
    return next((child for child in node.children if child.type in types), None)


def _supertype(definition) -> str | None:
    under = _child(_child(definition, "plsql_type_source"), "referenced_element") if definition.type == "create_type" else None
    return _name(under.child(under.child_count - 1)) if under is not None else None


def _steps(node) -> tuple[str, ...]:
    """`a.b(1).c` as ("a", "b", "()", "c")."""
    if node.type == "referenced_element":
        return tuple(_name(child) for child in node.children if child.type == "identifier")
    steps = ()
    for child in node.children:
        if child.type == "referenced_element":
            steps += _steps(child)
        elif child.type == "parameter":
            steps += (PARAMETERS,)
    return steps


def _walk(type_: Type, steps: tuple[str, ...]) -> tuple[Type, tuple[str, ...]]:
    """Follow steps through collections and records."""
    while steps and isinstance(type_, (list, dict)):
        type_ = type_[0] if isinstance(type_, list) else type_.get(name_key(steps[0]), UNKNOWN)
        steps = steps[1:]
    return type_, steps


class _Scope:
    """A piece of code and the names it sees."""

    def __init__(self, node, outer: "_Scope | None"):
        name = _container_name(node)
        self.start, self.end, self.outer = node.start_byte, node.end_byte, outer
        self.around = ((name,) if name else ()) + (outer.around if outer else ())
        self.routines = ((node.id,) if node.type in _ROUTINE_TYPES else ()) + (outer.routines if outer else ())
        self.in_sql = node.type in _SQL_TYPES or outer is not None and outer.in_sql
        self.variables: ChainMap[str, Type] = outer.variables.new_child() if outer else ChainMap()
        self.types: ChainMap[str, Type] = outer.types.new_child() if outer else ChainMap()  # declared in routines, also cursors
        if node.type == "create_type_body":
            self.variables["self"] = name


class _Scopes:
    """Types of the variables of one file."""

    def __init__(self, tree):
        matches = [m for _, m in _matches(_NAMES_QUERY, tree.root_node)]
        self._scopes = [_Scope(tree.root_node, None)]
        for node in sorted((m["scope"] for m in matches if "scope" in m), key=lambda n: n.start_byte):
            self._scopes.append(_Scope(node, self._enclosing(self._scopes[-1], node)))
        self._starts = [scope.start for scope in self._scopes]
        for m in matches:
            if "alias" in m:
                self.at(m["alias"]).variables[name_key(_text(m["alias"]))] = UNKNOWN
        # By their end: a cursor needs the types of its parameters.
        for m in sorted((m for m in matches if "declaration" in m), key=lambda m: m["declaration"].end_byte):
            self._declare(name_key(_text(m["name"])), m["declaration"])

    @staticmethod
    def _enclosing(scope: _Scope, node) -> _Scope:
        while scope.outer is not None and scope.end <= node.start_byte:
            scope = scope.outer
        return scope

    def at(self, node) -> _Scope:
        return self._enclosing(self._scopes[bisect_right(self._starts, node.start_byte) - 1], node)

    def _declare(self, name: str, declaration) -> None:
        scope = self.at(declaration)
        if declaration.type == "iterator":
            scope.variables[name] = self._loop_type(declaration, scope)
        elif declaration.type.startswith(("type_definition", "cursor_definition")):
            if declaration.type == "cursor_definition":
                scope = scope.outer
            if scope.routines:
                scope.types[name] = self._definition(declaration)
        else:
            scope.variables[name] = self._type(_child(declaration, "datatype"), scope)

    def value_type(self, node) -> Type:
        """What other files need to know about a definition: what a function returns, what a collection, record, object or cursor consists of, the variables of a package."""
        scope = self.at(node)
        if node.type in ("create_package", "create_package_body"):
            return {name: type_ for name, type_ in scope.variables.maps[0].items() if type_}
        if node.type.startswith("constructor"):
            return _name(node.child_by_field_name("name"))
        return self._definition(node)

    def _definition(self, node) -> Type:
        scope = self.at(node)
        if node.type == "create_type":
            node = _child(node, "plsql_type_source")
        if node.type == "cursor_definition":
            select = _child(node, "sql_statement_select")
            return self._row(select) if select is not None else {}
        if node.type == "type_definition_sub":
            return self._type(_child(node, "datatype"), scope)
        returned = _child(node, "return_declaration")
        if returned is not None:
            return self._type(_child(returned, "datatype"), scope)
        elements = _child(node, "type_definition_assoc_array", "type_definition_nested_table", "type_definition_varray")
        if elements is not None:
            return [self._type(_child(elements, "datatype"), scope)]
        fields = {name_key(_text(field.child(0))): self._type(_child(field, "datatype"), scope) for field in node.children if field.type == "field_definition"}
        return {name: type_ for name, type_ in fields.items() if type_}

    def _type(self, datatype, scope: _Scope) -> Type:
        """Declared type, None for plain data."""
        if datatype is None:
            return None
        element, last = datatype.child(0), datatype.child(datatype.child_count - 1)
        if element.type != "referenced_element":
            return _name(last) if element.type.startswith(_ORACLE_OBJECTS) else None
        names = _steps(element)
        if last.type == "kw_datatype_type":
            return self._value(names, scope) if name_key(names[0]) in scope.variables else None
        return self._named(names, scope)

    @staticmethod
    def _named(names: tuple[str, ...], scope: _Scope) -> Type:
        """Type with a name; the name of a table or cursor stands for its rows."""
        if not names:
            return None
        key = name_key(names[0])
        return scope.types[key] if len(names) == 1 and key in scope.types else ".".join(names)

    def _value(self, steps: tuple[str, ...], scope: _Scope) -> Type:
        """Type of what a chain stands for."""
        key = name_key(steps[0])
        if key not in scope.variables:
            return "=" + ".".join(steps)
        type_, rest = _walk(scope.variables[key], steps[1:])
        if not rest or type_ in (None, UNKNOWN):
            return type_
        return ".".join((type_ if type_.startswith("=") else f"=<{type_}>", *rest))

    def _loop_type(self, iterator, scope: _Scope) -> Type:
        expression = _child(iterator, "expression")
        source = expression.child(0) if expression is not None else None
        if source is None:
            return None
        if source.type == "scalar_subquery":
            return self._row(source)
        return self._named(tuple(step for step in _steps(source) if step != PARAMETERS), scope)

    def _row(self, select) -> dict:
        """Columns of a select that are objects."""
        row = {}
        columns = _child(select, "select_list")
        for column in columns.children if columns is not None else ():
            alias, expression = _child(column, "identifier"), _child(column, "expression")
            if alias is not None and expression is not None and expression.child(0).type == "ref_call":
                type_ = self._value(_steps(expression.child(0)), self.at(expression))
                if type_ not in (None, UNKNOWN):
                    row[name_key(_text(alias))] = type_
        return row

    def call(self, node, scope: _Scope, own_routines: set[str]) -> Call | None:
        """The names of a node, None if nothing in them can be a call."""
        steps = _steps(node)
        if len(steps) > 1 and steps[1] != PARAMETERS and name_key(steps[0]) in map(name_key, scope.around[: len(scope.routines)]):
            steps = steps[1:]  # routine.variable
        if not steps:
            return None
        type_, key = None, name_key(steps[0])
        before, after = node.prev_sibling, node.next_sibling
        if steps[-1] != PARAMETERS and (node.parent.type == "statement" or after is not None and after.type == "parameter" or before is not None and before.type == "kw_new"):
            steps += (PARAMETERS,)
        if before is not None and before.type == ".":  # (x as T).name
            cast = before.prev_sibling and before.prev_sibling.prev_sibling
            type_ = self._type(cast, scope) if cast is not None and cast.type == "datatype" else UNKNOWN
        elif key in scope.variables:
            type_, steps = _walk(scope.variables[key], steps[1:])
            if type_ is None or not steps:
                return None
        elif len(steps) == 1:
            if scope.in_sql:
                return None  # a column
            if key in own_routines:
                steps += (PARAMETERS,)
        if type_ == UNKNOWN and PARAMETERS not in steps:
            return None
        return Call(type_, steps, scope.around)


_scopes = _for_last(_Scopes)
