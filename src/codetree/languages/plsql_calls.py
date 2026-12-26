"""Which routine a PL/SQL call means.

Matching calls by the bare routine name links `Orders.getRow()` to the getRow of every package. PL/SQL leaves no such doubt: identifiers ignore case, a routine of another package is only reachable with the package in front, and an object calls the methods of its type and of the supertypes.

The type of an object can be known from more than its declaration: `vList(i).getLines()(1).persist()` is followed through list elements, return values, attributes, record fields and cursor columns.
"""

from collections import defaultdict
from itertools import takewhile
from typing import Iterable, NamedTuple

# Weight of a callee: the source says which routine it is, in the repo or not, or it only has the right name.
EXACT, NAME_ONLY = 1.0, 0.5

# A declared type: a name, [type] for a collection, {name: type} for a record, an object, a cursor or the variables of a package, None for plain data. "=a.b.()" is the type of the expression `a.b(...)`, "=<T>.b.()" the same for a variable of type T.
Type = str | list | dict | None

# Objects of any type, and objects only code outside of the repo knows.
UNKNOWN, OUTSIDE = "?", "!"

# Step of a chain: parameters or an index.
PARAMETERS = "()"

_OBJECT_TYPE_FILES = (".tps", ".tpb")
_COLLECTION_METHODS = {"count", "delete", "exists", "extend", "first", "last", "limit", "next", "prior", "trim"}
_GENERIC_FUNCTIONS = {"coalesce", "deref", "nvl", "nvl2", "treat", "value"}


class Call(NamedTuple):
    """Names that belong together and can contain calls."""

    type: str | None  # declared type of the variable in front
    steps: tuple[str, ...]  # what follows, or everything without a variable: `a.b(1).c` as ("a", "b", "()", "c")
    scope: tuple[str, ...]  # what encloses the call, innermost first: nested routine, routine, package or type


class Callee(NamedTuple):
    path: str  # "?" if the routine is not in the repo
    parent: str | None
    name: str
    weight: float


class _Value(NamedTuple):
    """What a part of a chain stands for."""

    type: Type  # as a name only an object type or a package
    package: str | None = None  # where the names in a collection or record are declared


def name_key(name: str) -> str:
    """PL/SQL ignores case, except in quotes. Here it is ignored there too: `MicAll` in the source is "MICALL" in generated code."""
    return name.strip('"').lower()


class PlsqlCallResolver:
    def __init__(self, files: dict):
        """`files` maps paths to indexed files."""
        self._symbols: dict[tuple[str | None, str], list[Callee]] = defaultdict(list)
        self._methods: dict[str, list[Callee]] = defaultdict(list)
        self._containers: set[str] = set()
        self._no_routines: set[Callee] = set()  # types and cursors
        self._types: dict[Callee, list[Type]] = defaultdict(list)
        self._supertypes: dict[str, str] = {}
        self._values: dict[tuple[str, str | None], list[_Value]] = {}
        for path, entry in files.items():
            is_type = path.lower().endswith(_OBJECT_TYPE_FILES)
            for item in entry.skeleton:
                name, parent = name_key(item["name"]), item["parent"]
                symbol = Callee(path, entry.spelling(parent) if parent else None, entry.spelling(item["name"]), EXACT)
                self._symbols[(name_key(parent) if parent else None, name)].append(symbol)
                if item.get("value_type"):
                    self._types[symbol].append(item["value_type"])
                if item.get("supertype"):
                    self._supertypes[name] = item["supertype"]
                if item["type"] in ("class", "type"):
                    self._no_routines.add(symbol)
                    if item["type"] == "class":
                        self._containers.add(name)
                elif is_type and parent:
                    self._methods[name].append(symbol._replace(weight=NAME_ONLY))

    def resolve(self, path: str, raw_calls: list) -> list[Callee]:
        """Everything a routine of the file calls, each callee once."""
        found: dict[tuple, Callee] = {}
        for type_, scope, chains in raw_calls:
            for chain in chains:
                self._follow(path, Call(type_, tuple(chain.split(".")), tuple(scope)), found)
        return sorted(found.values(), key=lambda callee: (callee.path, callee.parent or "", callee.name))

    @staticmethod
    def _add(found: dict, callee: Callee) -> None:
        key = callee[:3]
        if key not in found or found[key].weight < callee.weight:
            found[key] = callee

    # -- chains --------------------------------------------------------------

    def _follow(self, path: str, call: Call, found: dict) -> list[_Value]:
        """Add the callees of a chain to `found`. Returns what the chain stands for, several values if the source leaves it open, none for plain data."""
        steps = call.steps
        package = call.scope[-1] if call.scope else None
        if call.type is not None:
            values = self._values_of(call.type, package)
        else:
            values, steps = self._start(path, steps, call.scope, found)
        while steps and values:
            if steps[0] == PARAMETERS:
                values, steps = self._elements(values), steps[1:]
                continue
            name, called, weight = steps[0], steps[1:2] == (PARAMETERS,), EXACT if len(values) == 1 else NAME_ONLY
            values = self._unique(result for value in values for result in self._member(value, name, called, found, weight))
            steps = steps[1 + called:]
        return values

    def _start(self, path: str, steps: tuple[str, ...], scope: tuple[str, ...], found: dict) -> tuple[list[_Value], tuple[str, ...]]:
        """What the first name means, and the steps after it."""
        key, called = name_key(steps[0]), steps[1:2] == (PARAMETERS,)
        rest = steps[1 + called:]
        is_prefix = key in self._containers and not called
        for enclosing in (*map(name_key, scope), None):
            if not is_prefix or enclosing not in (key, None):  # no constructor
                in_file = [symbol for symbol in self._symbols.get((enclosing, key), ()) if symbol.path == path]
                if in_file:
                    return self._use(in_file, called, found), rest
        if scope:
            members = [] if key == name_key(scope[-1]) else self._members(scope[-1], key)[0]
            values = self._use(members, called, found) if members else self._field(scope[-1], key, called)
            if values is not None:
                return values, rest
        if is_prefix:
            return [_Value(steps[0])], rest
        # What a trigger declares has no parent either, but nobody else can call it.
        standalone = [symbol for symbol in self._symbols.get((None, key), ()) if not symbol.path.lower().endswith(".trg")]
        if standalone:
            return self._use(standalone, called, found), rest
        names = tuple(takewhile(lambda step: step != PARAMETERS, steps))
        if len(names) > 1 and name_key(names[1]) in self._containers:
            return self._start(path, steps[1:], scope, found)  # the first name is a schema
        if names in ((), steps):
            return [], ()
        if len(names) == 1 or name_key(names[-1]) not in _COLLECTION_METHODS:
            self._add(found, Callee("?", names[-2] if len(names) > 1 else None, names[-1], EXACT))
        return [_Value(UNKNOWN if key in _GENERIC_FUNCTIONS else OUTSIDE)], steps[len(names) + 1:]

    def _member(self, value: _Value, name: str, called: bool, found: dict, weight: float) -> list[_Value]:
        """What a name after a value means."""
        key = name_key(name)
        if isinstance(value.type, list):
            return []
        if isinstance(value.type, dict):
            values = self._values_of(value.type.get(key, value.type.get("*", UNKNOWN)), value.package)
            return self._elements(values) if called else values
        if value.type in (UNKNOWN, OUTSIDE):
            if key in _COLLECTION_METHODS:
                return []
            if called:
                candidates = self._methods.get(key) if value.type == UNKNOWN else None
                for callee in candidates or [Callee("?", None, name, NAME_ONLY)]:
                    self._add(found, callee)
            return [value]
        members, outside = self._members(value.type, key)
        if members:
            return self._use(members, called, found, weight)
        values = self._field(value.type, key, called)
        if values is not None or outside is None or key in _COLLECTION_METHODS:
            return values or []
        if called:
            self._add(found, Callee("?", outside, name, weight))
        return [_Value(OUTSIDE)]

    def _use(self, symbols: list[Callee], called: bool, found: dict, weight: float = EXACT) -> list[_Value]:
        """A name that means `symbols`: a routine, or with parameters also a constructor or a cursor."""
        values = []
        for symbol in symbols:
            is_routine = symbol not in self._no_routines
            if called or is_routine:
                self._add(found, symbol._replace(weight=weight))
            if symbol.parent is None and not is_routine:
                values += self._values_of(symbol.name, None)
            else:
                for type_ in self._types.get(symbol, ()):
                    values += self._values_of(type_, symbol.parent)
        return self._unique(values)

    # -- types ---------------------------------------------------------------

    @staticmethod
    def _unique(values: Iterable[_Value]) -> list[_Value]:
        """Each value once: a specification and its body can write the same type in different case."""
        values = list(values)
        return list({str(value).lower(): value for value in sorted(values, key=str)}.values()) if len(values) > 1 else values

    def _elements(self, values: list[_Value]) -> list[_Value]:
        """What an index or a second pair of parentheses reads."""
        results = []
        for value in values:
            if isinstance(value.type, list):
                results += self._values_of(value.type[0], value.package)
            elif isinstance(value.type, dict) or value.type in (UNKNOWN, OUTSIDE):
                results.append(value)
            else:
                results.append(_Value(UNKNOWN if name_key(value.type) in self._containers else OUTSIDE))
        return self._unique(results)

    def _values_of(self, type_: Type, package: str | None) -> list[_Value]:
        """What a variable of a type holds. Names without a prefix in the type belong to `package`."""
        if type_ is None:
            return []
        if not isinstance(type_, str):
            return [_Value(type_, package)]
        key = (type_, package)
        if key not in self._values:
            self._values[key] = [_Value(UNKNOWN)]  # for types that refer to themselves
            self._values[key] = self._named(type_, package)
        return self._values[key]

    def _named(self, type_: str, package: str | None) -> list[_Value]:
        if type_ in (UNKNOWN, OUTSIDE):
            return [_Value(type_)]
        if type_.startswith("="):
            start, chain = type_[2:].split(">.", 1) if type_.startswith("=<") else (None, type_[1:])
            return self._follow("", Call(start, tuple(chain.split(".")), (package,) if package else ()), {})
        *prefix, name = type_.split(".")
        key, owner = name_key(name), prefix[-1] if prefix else package
        declared = [symbol for symbol in self._symbols.get((name_key(owner), key), ()) if symbol in self._no_routines] if owner else []
        if declared:
            return self._unique(value for symbol in declared for type_ in self._types.get(symbol, ()) for value in self._values_of(type_, symbol.parent))
        in_schema = self._symbols.get((None, key), ())
        if prefix and not in_schema:
            return [_Value({"*": OUTSIDE})]  # record or collection of an outside package
        for symbol in in_schema:
            for definition in self._types.get(symbol, ()):
                if isinstance(definition, list):
                    return [_Value(definition)]
        return [_Value(in_schema[0].name if in_schema else name)]

    def _field(self, container: str, key: str, called: bool) -> list[_Value] | None:
        """Values of a package variable or an attribute, own or inherited. None if there is no such name, or if it is known to be plain data."""
        seen = set()
        while (container_key := name_key(container)) not in seen:
            seen.add(container_key)
            for symbol in self._symbols.get((None, container_key), ()):
                for fields in self._types.get(symbol, ()):
                    if isinstance(fields, dict) and key in fields:
                        values = self._values_of(fields[key], container)
                        return self._elements(values) if called else values
            container = self._supertypes.get(container_key, container)
        return None

    def _members(self, container: str, name: str) -> tuple[list[Callee], str | None]:
        """Routines `name` of a package or type, own or inherited. Without a hit the second value names the container to look in outside of the repo; None if the repo has it."""
        seen = set()
        while (key := name_key(container)) in self._containers and key not in seen:
            seen.add(key)
            if (key, name) in self._symbols:
                return self._symbols[(key, name)], None
            if key not in self._supertypes:
                return [], None
            container = self._supertypes[key]
        return [], container
