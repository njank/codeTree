"""Tests for the Oracle PL/SQL language plugin."""

from pathlib import Path

import pytest

pytest.importorskip("tree_sitter_plsql")

from codetree.languages.plsql import PlsqlPlugin, _for_last  # noqa: E402

FIXTURES = Path(__file__).parent.parent / "fixtures" / "plsql"

plugin = PlsqlPlugin()


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# -- skeleton ---------------------------------------------------------------


def test_skeleton_spec_symbols():
    sk = plugin.extract_skeleton(_read("customer_pkg.pks"))
    by_name = {}
    for item in sk:
        by_name.setdefault(item["name"].lower(), []).append(item)

    assert "customer_pkg" in by_name
    assert by_name["customer_pkg"][0]["type"] == "class"
    assert by_name["customer_pkg"][0]["parent"] is None

    # members carry the package as parent
    assert by_name["getcustomer"][0]["parent"].lower() == "customer_pkg"
    assert by_name["getcustomer"][0]["type"] == "method"
    # overloads: two declarations
    assert len(by_name["getcustomer"]) == 2

    assert "curactive" in by_name
    assert by_name["curactive"][0]["type"] == "type"
    assert "treccustomer" in by_name
    assert "ttabcustomers" in by_name


def test_skeleton_body_nested_routine():
    sk = plugin.extract_skeleton(_read("customer_pkg.pkb"))
    validate = [i for i in sk if i["name"].lower() == "validate"]
    assert len(validate) == 1
    # nested routine's parent is the ENCLOSING routine, not the package
    assert validate[0]["parent"].lower() == "savecustomer"


def test_skeleton_params_and_doc():
    sk = plugin.extract_skeleton(_read("customer_pkg.pks"))
    get1 = [i for i in sk if i["name"].lower() == "getcustomer"][0]
    assert "pnid" in get1["params"].lower()
    assert get1["doc"].startswith("Returns the customer record")


def test_params_leave_out_comments():
    skeleton = plugin.extract_skeleton("""create package orders is
  procedure save(pnId in number, -- id, größer als 0
                 psText in varchar2 default 'a -- b',
                 -- pnOld in number,
                 pnMax in number default 5 -- the last one
                );
  procedure load(pnId /* key */ in number/* id */default 0, psText in varchar2 default '/* c */');
end;""".encode())
    params = {item["name"]: item["params"] for item in skeleton}
    assert params["save"] == "(pnId in number, psText in varchar2 default 'a -- b', pnMax in number default 5 )"
    assert params["load"] == "(pnId in number default 0, psText in varchar2 default '/* c */')"


def _docs(source: str, encoding: str = "utf-8") -> dict:
    return {item["name"]: item["doc"] for item in plugin.extract_skeleton(source.encode(encoding))}


def test_doc_is_the_closest_comment_that_says_something():
    docs = _docs("""create or replace package orders is
  cnMax constant number := 5; -- Most lines of an order
  procedure load;
  /** Saves the order. */
  /* save */
  -- private
  procedure save;
  -- About the next procedures

  /** Deletes the order. */
  procedure remove;
  -- Totals of all orders

  -- private
  procedure calcTotals;
  -- Counts the lines
  -- of an order
  function countLines return number;
end;""")
    assert docs == {"orders": "", "load": "", "save": "Saves the order.", "remove": "Deletes the order.", "calcTotals": "", "countLines": "Counts the lines of an order"}


@pytest.mark.parametrize("start", ["package orders is", "package body orders is", "type orders as object (", "type body orders is"])
def test_comment_at_the_start_describes_the_package_or_type(start):
    kind, end = ("member procedure save", ");") if "object" in start else ("procedure save", "end;")
    if "body" in start:
        kind += " is begin null; end;"
    elif end == "end;":
        kind += ";"

    def docs(comments: str) -> tuple:
        found = _docs(f"create or replace {start}\n{comments}{kind}\n{end}")
        return found["orders"], found["save"]

    assert docs("/** All orders. @headcom */\n") == ("All orders.", "")
    assert docs("/** All orders\n* $Rev$ */\n/** Saves the order */\n") == ("All orders", "Saves the order")
    assert docs("/** All orders */\n/** Saves the order */\n") == ("All orders", "Saves the order")
    assert docs("/** All orders\n* $Rev$ */\n") == ("All orders", "")
    assert docs("/** All orders */\n\n") == ("All orders", "")
    assert docs("/** Saves the order */\n") == ("", "Saves the order")
    assert docs("-- Saves the order\n-- and its lines\n") == ("", "Saves the order and its lines")


def test_doc_of_a_package_or_type_without_a_member_below_the_comment():
    assert _docs("create package orders is\n/** All orders */\ncnMax constant number := 5;\nprocedure save;\nend;") == {"orders": "All orders", "save": ""}
    assert _docs("create type orders as object (\n/** All orders */\n)") == {"orders": "All orders"}
    assert _docs("create type orders is table of number\n/** List of orders. @headcom */\n;") == {"orders": "List of orders."}
    assert _docs("/** All orders */\ncreate package orders is\n/** Older text. @headcom */\nprocedure save;\nend;") == {"orders": "All orders", "save": ""}


def test_doc_of_type_members():
    docs = _docs("""create or replace type invoice under document (
  /** Compares two invoices */
  map member function hash return number,
  nLines number, -- Number of lines
  overriding member procedure save,
  /** Reads an invoice */
  not final static function load(pnId number) return invoice
);""")
    assert docs == {"invoice": "", "hash": "Compares two invoices", "save": "", "load": "Reads an invoice"}


def test_doc_in_an_old_encoding():
    source = "create package orders is\n  -- Prüft die Größe\n  procedure check_size;\nend;"
    assert _docs(source, "cp1252")["check_size"] == _docs(source)["check_size"] == "Prüft die Größe"


def test_skeleton_lines_are_one_based():
    sk = plugin.extract_skeleton(_read("customer_pkg.pks"))
    pkg = [i for i in sk if i["name"].lower() == "customer_pkg"][0]
    assert pkg["line"] == 1


# -- symbol source ------------------------------------------------------------


def test_symbol_source_function():
    src, line = plugin.extract_symbol_source(_read("customer_pkg.pkb"), "saveCustomer")
    assert src.lower().startswith("procedure savecustomer")
    assert "end saveCustomer" in src


def test_symbol_source_case_insensitive():
    assert plugin.extract_symbol_source(_read("customer_pkg.pkb"), "SAVECUSTOMER") is not None


def test_symbol_source_prefers_definition_over_declaration():
    src, _ = plugin.extract_symbol_source(_read("customer_pkg.pkb"), "getCustomer")
    assert "begin" in src.lower()


def test_symbol_source_missing():
    assert plugin.extract_symbol_source(_read("customer_pkg.pkb"), "nosuch") is None


# -- calls ---------------------------------------------------------------------


def test_calls_in_function():
    calls = plugin.extract_calls_in_function(_read("customer_pkg.pkb"), "getCustomer")
    lower = {c.lower() for c in calls}
    assert "logaccess" in lower
    assert "upper" in lower


def test_calls_not_from_comments_or_strings():
    calls = plugin.extract_calls_in_function(_read("customer_pkg.pkb"), "saveCustomer")
    lower = {c.lower() for c in calls}
    assert "validate" in lower


def test_calls_contain_no_constants_fields_or_collections():
    source = b"""create or replace package body p is
function total return number is begin return 1; end;
procedure run is
  tab TTab;
begin
  if Orders.cnMax = tab(1).amount + total - cnMin then Orders.flush; end if;
  tab.extend(helper(2));
end;
end;
"""
    assert plugin.extract_calls_in_function(source, "run") == ["extend", "flush", "helper", "total"]


def test_raw_calls_name_type_scope_and_chain():
    source = b"""create or replace package body p is
procedure run is
  doc Doc;
  procedure save is begin doc.print(); Orders.flush; end;
begin
  doc.getLines()(1).save(total(2));
  doc.getSid();
  Orders.flush;
  audit(1);
end;
end;
"""
    nested = [["Doc", ["save", "run", "p"], ["print.()"]], [None, ["save", "run", "p"], ["Orders.flush.()"]]]
    own = [["Doc", ["run", "p"], ["getLines.().().save.()", "getSid.()"]], [None, ["run", "p"], ["Orders.flush.()", "audit.()", "total.()"]]]
    assert plugin.raw_calls(source, {"name": "save", "parent": "run"}) == nested
    assert plugin.raw_calls(source, {"name": "run", "parent": "p"}) == [own[0], nested[0], own[1], nested[1]]


def test_result_is_kept_for_the_last_argument():
    seen = []
    length = _for_last(lambda text: seen.append(text) or len(text))
    assert [length(text) for text in ("a", "a", "bc", "bc", "a")] == [1, 1, 2, 2, 1]
    assert seen == ["a", "bc", "a"]


def test_skeleton_names_types_only_where_they_lead_to_calls():
    source = b"""create or replace package p is
cnMax constant number := 1;
gSid tab.sid%type;
gRow tab%rowtype;
gDoc Doc;
type TRow is record (sid tab.sid%type, name varchar2(10), doc Doc);
type TDocs is table of Doc;
function getDoc(pSid number) return Doc;
function getSid return number;
end;
"""
    types = {item["name"]: item["value_type"] for item in plugin.extract_skeleton(source) if "value_type" in item}
    assert types == {"p": {"grow": "tab", "gdoc": "Doc"}, "TRow": {"doc": "Doc"}, "TDocs": ["Doc"], "getDoc": "Doc"}


def test_calls_unknown_function():
    assert plugin.extract_calls_in_function(_read("customer_pkg.pkb"), "nosuch") == []


# -- usages ----------------------------------------------------------------------


def test_usages_exclude_comments_and_strings():
    source = _read("customer_pkg.pkb")
    usages = plugin.extract_symbol_usages(source, "getCustomer")
    lines = [u["line"] for u in usages]
    text = source.decode()
    for u in usages:
        line_text = text.splitlines()[u["line"] - 1]
        # occurrence is a real identifier: starts exactly at col
        assert line_text[u["col"] : u["col"] + len("getCustomer")].lower() == "getcustomer"
    # line 8 comment / line 9 string literal must NOT be reported
    comment_line = next(
        i + 1 for i, l in enumerate(text.splitlines()) if "in this comment" in l
    )
    assert comment_line not in lines


def test_usages_case_insensitive():
    usages = plugin.extract_symbol_usages(_read("customer_pkg.pkb"), "GETCUSTOMER")
    assert usages  # finds getCustomer occurrences regardless of case


# -- misc ------------------------------------------------------------------------


def test_imports_empty():
    assert plugin.extract_imports(_read("customer_pkg.pkb")) == []


def test_check_syntax_ok():
    assert plugin.check_syntax(_read("customer_pkg.pkb")) is False
    assert plugin.check_syntax(_read("customer_pkg.pks")) is False


def test_check_syntax_broken():
    assert plugin.check_syntax(b"create or replace package p is\n  function ( broken") is True


def test_empty_file():
    assert plugin.extract_skeleton(b"") == []


def test_complexity():
    c = plugin.compute_complexity(_read("customer_pkg.pkb"), "saveCustomer")
    assert c is not None
    assert c["total"] >= 3  # if + for-loop + exception handler
    assert c["breakdown"].get("if") == 1
    assert c["breakdown"].get("for") == 1


def test_variables():
    vs = plugin.extract_variables(_read("customer_pkg.pkb"), "getCustomer")
    names = {v["name"].lower() for v in vs}
    assert "vreccustomer" in names
    assert "pnsid" in names or "psname" in names  # parameters included
    # nested routine's locals stay out of the outer routine
    vs_save = plugin.extract_variables(_read("customer_pkg.pkb"), "saveCustomer")
    save_names = {v["name"].lower() for v in vs_save}
    assert "vbok" not in save_names


# -- registry ----------------------------------------------------------------------


def test_registry_registration():
    from codetree.registry import PLUGINS

    for ext in (".pks", ".pkb", ".prc", ".fct", ".tps", ".tpb", ".trg"):
        assert ext in PLUGINS, f"{ext} not registered"
    assert ".sql" not in PLUGINS or not isinstance(PLUGINS.get(".sql"), PlsqlPlugin)
