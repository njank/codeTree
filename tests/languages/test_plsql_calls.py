"""Which routine a PL/SQL call means: package prefixes, case, scope and types."""

import pytest

pytest.importorskip("tree_sitter_plsql")

from codetree.graph.builder import GraphBuilder  # noqa: E402
from codetree.graph.store import GraphStore  # noqa: E402
from codetree.indexer import Indexer  # noqa: E402


def routine(name, code="null;", declare=""):
    return f"function {name}(p number default 1) return number is\n{declare}\nbegin\n{code}\nreturn 1;\nend {name};\n"


def package(name, *routines):
    return f"create or replace package body {name} is\n{''.join(routines)}end {name};\n/\n"


def object_type(name, *methods, under="", code=None, attributes="attr number"):
    """Specification and body of an object type; "getRow Row" is a method with its return type, `code` maps methods to their code."""
    head = f"under {under}" if under else "as object"
    heads = {m.split()[0]: f"member function {m.split()[0]} return {(m.split() + ['number'])[1]}" for m in methods}
    spec = f"create or replace type {name} {head} (" + ",\n".join([attributes, *heads.values()]) + ") not final;\n/\n"
    body = f"create or replace type body {name} is\n" + "".join(f"{h} is\nbegin\n{(code or {}).get(m, 'null;')}\nreturn 1;\nend;\n" for m, h in heads.items()) + "end;\n/\n"
    return {f"{name}.tps": spec, f"{name}.tpb": body}


def specification(name, *declarations):
    return {f"{name.lower()}.pks": f"create or replace package {name} is\n" + "\n".join(declarations) + f"\nend {name};\n/\n"}


def method(name, *methods):
    """Specification and body of methods as certain callees."""
    return {f"{name}.{extension}::{name}.{m}": 1.0 for extension in ("tps", "tpb") for m in methods}


TYPES = {
    **object_type("Shipment", "getSid", "getInvoices InvoiceList", "getMain Invoice", attributes="main Invoice, invoices InvoiceList"),
    **object_type("Invoice", "getSid"),
    "InvoiceList.tps": "create or replace type InvoiceList as table of Invoice;\n/\n",
}
ORDERS = {"orders.pkb": package("Orders", routine("GetRow"), routine("Flush"))}
INVOICES = {"invoices.pkb": package("Invoices", routine("GetRow"))}


@pytest.fixture
def calls(tmp_path):
    """Build the graph of some files and return the callees of one routine with their weight."""
    stores = []

    def build(files, caller):
        for path, text in files.items():
            (tmp_path / path).write_text(text)
        store = GraphStore(str(tmp_path))
        stores.append(store)
        store.open()
        GraphBuilder(str(tmp_path), store).build()
        return {edge.target_qn: edge.weight for edge in store.edges_from(caller, "CALLS")}

    yield build
    for store in stores:
        store.close()


def run(code, declare=""):
    return {"report.pkb": package("Report", routine("run", code, declare))}


RUN = "report.pkb::Report.run"


def test_prefix_selects_the_package(calls):
    assert calls({**ORDERS, **INVOICES, **run("x := orders.getRow(1);")}, RUN) == {"orders.pkb::Orders.GetRow": 1.0}


def test_schema_in_front_of_the_package(calls):
    assert calls({**ORDERS, **INVOICES, **run("x := app.Orders.GetRow(1);")}, RUN) == {"orders.pkb::Orders.GetRow": 1.0}


def test_own_routine_wins_in_any_case(calls):
    own = {"quota.pkb": package("Quota", routine("GetRow"), routine("book", "x := getRow(1);"))}
    assert calls({**ORDERS, **INVOICES, **own}, "quota.pkb::Quota.book") == {"quota.pkb::Quota.GetRow": 1.0}


def test_call_without_prefix_never_reaches_another_package(calls):
    assert calls({**ORDERS, **run("x := getRow(1);")}, RUN) == {"?::getRow": 1.0}


def test_unknown_package_keeps_its_prefix(calls):
    assert calls({**ORDERS, **run("DBMS_OUTPUT.put_line('x');")}, RUN) == {"?::DBMS_OUTPUT.put_line": 1.0}


def test_calls_without_parentheses(calls):
    code = "Orders.flush;\nx := Orders.GetRow;\ny := Orders.cnMax + Settings.cnMin;\nselect a into z from t where b = Invoices.getRow;"
    assert calls({**ORDERS, **INVOICES, **run(code)}, RUN) == {
        "orders.pkb::Orders.Flush": 1.0, "orders.pkb::Orders.GetRow": 1.0, "invoices.pkb::Invoices.GetRow": 1.0,
    }


def test_variables_and_fields_are_no_calls(calls):
    declare = "vTab Orders.TTab;\nGetRow Orders.TTab;\nvRec t%rowtype;\nflush number;"
    code = "vTab.extend();\nx := vTab(1).getRow;\ny := GetRow(1);\nz := vRec.getRow + flush;"
    assert calls({**ORDERS, **run(code, declare)}, RUN) == {}


def test_column_named_like_a_routine_is_no_call(calls):
    files = {"stock.pkb": package("Stock", routine("amount"), routine("read", "select amount into x from t;"), routine("add", "x := amount;"))}
    assert calls(files, "stock.pkb::Stock.read") == {}
    assert calls(files, "stock.pkb::Stock.add") == {"stock.pkb::Stock.amount": 1.0}


def test_routine_name_in_front_of_its_own_variable_is_no_call(calls):
    code = "select 1 into x from t where a = run.p and b = run.vDoc.getSid();\nx := nested(1);"
    nested = routine("nested", "x := run.vDoc.getSid() + nested.p + Report.gDoc.getSid();\nx := run(1);", "gDoc Invoice;")
    files = {**TYPES, "report.pkb": package("Report", "gDoc Shipment;\n", routine("run", code, "vDoc Invoice;\n" + nested))}
    assert calls(files, "report.pkb::run.nested") == {**method("Invoice", "getSid"), **method("Shipment", "getSid"), RUN: 1.0}
    assert calls({**TYPES, **run("select 1 into x from t where a = run.p and b = run.vDoc.getSid();", "vDoc Invoice;")}, RUN) == method("Invoice", "getSid")


def test_type_of_a_parameter_is_no_constructor_call(calls):
    body = "create or replace type body Shipment is\nconstructor function Shipment return self as result is begin return; end;\nmember procedure clone(p in out Shipment) is v Shipment; begin null; end;\nend;\n/\n"
    assert calls({"Shipment.tpb": body}, "Shipment.tpb::Shipment.clone") == {}


def test_nested_routines_of_the_same_name_keep_their_own_calls(calls):
    files = {**ORDERS, **INVOICES, "batch.pkb": package(
        "Batch", routine("a", declare=routine("cleanup", "Orders.flush;")), routine("b", declare=routine("cleanup", "x := Invoices.getRow;")),
    )}
    assert calls(files, "batch.pkb::a.cleanup") == {"orders.pkb::Orders.Flush": 1.0}
    assert calls(files, "batch.pkb::b.cleanup") == {"invoices.pkb::Invoices.GetRow": 1.0}


def test_nested_routine_hides_the_one_of_the_package(calls):
    files = {"batch.pkb": package(
        "Batch", routine("cleanup"),
        routine("a", "x := cleanup(1);", routine("cleanup")),
        routine("b", "x := cleanup(1);", routine("cleanup")),
        routine("c", "x := cleanup(1);"),
    )}
    assert calls(files, "batch.pkb::Batch.a") == {"batch.pkb::a.cleanup": 1.0}
    assert calls(files, "batch.pkb::Batch.b") == {"batch.pkb::b.cleanup": 1.0}
    assert calls(files, "batch.pkb::Batch.c") == {"batch.pkb::Batch.cleanup": 1.0}


def test_object_variable_calls_the_method_of_its_type(calls):
    files = {**object_type("Shipment", "getSid"), **object_type("Invoice", "getSid"), **run("x := v.getSid();", "v Shipment;")}
    assert calls(files, RUN) == {"Shipment.tpb::Shipment.getSid": 1.0, "Shipment.tps::Shipment.getSid": 1.0}


def test_inherited_methods(calls):
    files = {
        **object_type("Base", "getSid"),
        **object_type("Shipment", "check", under="Base", code={"check": "x := self.getSid() + getSid();"}),
        **object_type("Invoice", "getSid"),
        **run("x := v.getSid();", "v Shipment;"),
    }
    inherited = {"Base.tpb::Base.getSid": 1.0, "Base.tps::Base.getSid": 1.0}
    assert calls(files, RUN) == inherited
    assert calls(files, "Shipment.tpb::Shipment.check") == inherited


@pytest.mark.parametrize("head", ["Special under Shipment", "app.Special under app.Shipment", '"SPECIAL" under "APP"."SHIPMENT"', "Special force under Shipment", "Special authid definer under Shipment"])
def test_supertype_in_every_notation(calls, head):
    files = {**TYPES, "special.tps": f"create or replace type {head} (extra number);\n/\n", **run("x := v.getSid();", "v Special;")}
    assert calls(files, RUN) == method("Shipment", "getSid")


def test_supertype_of_another_repo_is_named(calls):
    files = {**object_type("Shipment", "check", under="Base"), **run("x := v.getSid();", "v Shipment;")}
    assert calls(files, RUN) == {"?::Base.getSid": 1.0}


@pytest.mark.parametrize("column, value", [("value(t) obj", {"?::value": 1.0}), ("t.obj", {}), ("t.a || t.b as obj", {}), ("t.*", {})])
def test_method_of_an_unknown_object_is_matched_by_name(calls, column, value):
    files = {**TYPES, **ORDERS, **run(f"for r in (select {column} from tab t) loop\nx := r.obj.getSid();\nr.obj.extend(1);\nx := r.obj.getSid;\nend loop;")}
    assert calls(files, RUN) == value | {qn: 0.5 for name in ("Shipment", "Invoice") for qn in method(name, "getSid")}


def test_method_of_an_unknown_object_is_not_the_own_routine(calls):
    own = {"quota.pkb": package("Quota", routine("getSid"), routine("book", "x := Depot.find().getSid();"))}
    assert calls(own, "quota.pkb::Quota.book") == {"?::Depot.find": 1.0, "?::getSid": 0.5}


@pytest.mark.parametrize("call, function", [("Depot.find(1).getSid()", {"?::Depot.find": 1.0}), ("vRow.doc.getSid()", {}), ("vRow.docs(1).getSid()", {}), ("vList(1).getSid()", {})])
def test_object_from_outside_has_no_type_of_this_repo(calls, call, function):
    assert calls({**TYPES, **run(f"x := {call};", "vRow Depot.TRow;\nvList DepotList;")}, RUN) == {**function, "?::getSid": 0.5}


def test_constructor(calls):
    found = calls({**object_type("Shipment", "getSid"), **run("v := Shipment(1);")}, RUN)
    assert found == {"Shipment.tpb::Shipment": 1.0, "Shipment.tps::Shipment": 1.0}


def test_routine_inside_a_trigger_is_private(calls):
    trigger = "create or replace trigger trg before insert on t for each row\ndeclare\nprocedure notify(p number) is begin null; end;\nbegin\nnotify(1);\nend;\n/\n"
    files = {"trg.trg": trigger, **run("notify(1);")}
    assert calls(files, "trg.trg::trg") == {"trg.trg::notify": 1.0}
    assert calls(files, RUN) == {"?::notify": 1.0}


def test_blast_radius_follows_the_prefix(tmp_path):
    for path, text in {**ORDERS, **INVOICES, **run("x := Orders.getRow(1);")}.items():
        (tmp_path / path).write_text(text)
    indexer = Indexer(str(tmp_path))
    indexer.build()
    assert [caller["name"] for caller in indexer.get_blast_radius("orders.pkb", "GetRow")["callers"]] == ["run"]
    assert indexer.get_blast_radius("invoices.pkb", "GetRow")["callers"] == []


@pytest.mark.parametrize("declaration, call", [
    ("v InvoiceList;", "v(1).getSid()"),
    ("v InvoiceList;", "v(v.last).getSid()"),
    ("type TInvoices is table of Invoice index by pls_integer;\nv TInvoices;", "v(1).getSid()"),
    ("type TMatrix is table of InvoiceList;\nv TMatrix;", "v(1)(2).getSid()"),
    ("type TInvoices is varray(9) of invoice;\nv TInvoices;", "v(1).getSid"),
    ("v Stock.TInvoices;", "v(1).getSid()"),
    ("v TOwn;", "v(1).getSid()"),
    ("subtype TInvoice is Invoice;\nv TInvoice;", "v.getSid()"),
    ("v app.Invoice;", "v.getSid()"),
    ("type TRow is record (sid number, Inv Invoice);\nv TRow;", "V.INV.GETSID()"),
    ("type TRow is record (sid number, inv InvoiceList);\ntype TRows is table of TRow;\nv TRows;", "v(1).inv(2).getSid()"),
    ("v Stock.TRow;", "v.inv.getSid()"),
    ("v Stock.TRow;", "v.other(1).getSid()"),
    ("v Stock.TRow;", "Stock.gRow.other(1).getSid()"),
    ("v Stock.curRow%rowtype;", "v.inv.getSid()"),
    ("a Invoice;\nv a%type;", "v.getSid()"),
    ("", "gOwn.getSid()"),
    ("", "gBody(1).getSid()"),
    ("", "Stock.gInvoices(1).getSid()"),
    ("", "Stock.gRow.inv.getSid()"),
    ("v Base;", "treat(v as Invoice).getSid()"),
])
def test_declared_types(calls, declaration, call):
    files = {
        **TYPES,
        **specification("Stock", "type TInvoices is table of Invoice;", "type TRow is record (inv Invoice, other TInvoices);", "gInvoices TInvoices;", "gRow TRow;", "cursor curRow is select 1 sid, new Invoice(1) as other, Invoice(1) as inv from dual;"),
        **specification("Report", "type TOwn is table of Invoice;", "gOwn Invoice;"),
        "report.pkb": package("Report", "gBody TOwn;\n", routine("run", f"x := {call};", declaration)),
    }
    assert calls(files, RUN) == method("Invoice", "getSid")


@pytest.mark.parametrize("call, expected", [
    ("Shipment.getMain().getSid()", method("Shipment", "getMain")),
    ("Shipment.getMain.getSid", method("Shipment", "getMain")),
    ("Shipment.getInvoices()(1).getSid()", method("Shipment", "getInvoices")),
    ("Shipment(1).getMain().getSid()", {"Shipment.tps::Shipment": 1.0, "Shipment.tpb::Shipment": 1.0, **method("Shipment", "getMain")}),
    ("Stock.getInvoice(1).getSid()", {"stock.pks::Stock.getInvoice": 1.0}),
    ("getOwn(1).getSid()", {"report.pkb::Report.getOwn": 1.0}),
    ("getNested().getSid()", {"report.pkb::run.getNested": 1.0}),
    ("find(1).getSid()", {"find.fct::find": 1.0}),
])
def test_type_of_a_result(calls, call, expected):
    own = "function getOwn(p number) return Invoice is begin return null; end;\n"
    files = {
        **TYPES,
        **specification("Stock", "function getInvoice(p number) return Invoice;"),
        "find.fct": "create or replace function find(p number) return invoice is\nbegin\nreturn null;\nend;\n/\n",
        "report.pkb": package("Report", own, routine("run", f"x := {call};", "function getNested return Invoice is begin return null; end;")),
    }
    assert calls(files, RUN) == {**expected, **method("Invoice", "getSid")}


SPECIAL = """create or replace type body Special is
constructor function Special return self as result is begin return; end;
static function first return Special is begin return null; end;
member procedure check(p Special) is
x number;
begin
{}
end;
end;
/
"""


@pytest.mark.parametrize("call, others", [
    ("self.main.getSid()", {}),
    ("main.getSid", {}),
    ("self.invoices(1).getSid()", {}),
    ("invoices(1).getSid()", {}),
    ("(self as Shipment).main.getSid()", {}),
    ("(self as Shipment).getMain(1).getSid()", {**method("Shipment", "getMain"), **{qn: 0.5 for qn in method("Shipment", "getSid")}}),
    ("p.main.getSid()", {}),
    ("Special().main.getSid()", {"Special.tpb::Special.Special": 1.0}),
    ("Special.first().main.getSid()", {"Special.tpb::Special.first": 1.0}),
])
def test_attributes_own_and_inherited(calls, call, others):
    files = {**TYPES, "Special.tps": "create or replace type Special under Shipment (extra number, member procedure check(p Special));\n/\n", "Special.tpb": SPECIAL.format(f"x := {call};")}
    found = calls(files, "Special.tpb::Special.check")
    assert {qn: found[qn] for qn in found if qn.startswith("Invoice")}.keys() == method("Invoice", "getSid").keys()
    assert {qn: found[qn] for qn in found if not qn.startswith("Invoice")} == others
    assert (0.5 in found.values()) == (0.5 in others.values())


def test_attribute_next_to_an_outside_supertype(calls):
    files = {
        "Special.tps": "create or replace type Special under Depot (names NameList);\n/\n",
        "NameList.tps": "create or replace type NameList as table of varchar2(10);\n/\n",
        "Special.tpb": SPECIAL.format("x := self.names(1);\nx := names(1);\nx := self.open(1);"),
    }
    assert calls(files, "Special.tpb::Special.check") == {"?::Depot.open": 1.0}


@pytest.mark.parametrize("loop, cursor", [
    ("r in cur(vShipment)", {"report.pkb::run.cur": 1.0}),
    ("r in curOwn", {}),
    ("r in curMine", {}),
    ("r in Stock.curAll(1)", {"stock.pks::Stock.curAll": 1.0}),
    ("r in (select p.getMain() inv from dual)", {}),
])
def test_columns_of_a_cursor(calls, loop, cursor):
    declare = "vShipment Shipment;\np Shipment;\ncursor cur(s Shipment) is select s.sid, s.getMain(), s.getMain() inv from dual;"
    files = {
        **TYPES,
        **specification("Stock", "cursor curAll(p number) is select Shipment.getMain(p) as inv from dual;"),
        "report.pkb": package("Report", "cursor curOwn is select Shipment.getMain() inv from dual;\ncursor curMine is select getOwn(1) inv from dual;\nfunction getOwn(p number) return Invoice is begin return null; end;\n", routine("run", f"for {loop} loop\nx := r.inv.getSid();\nend loop;", declare)),
    }
    assert calls(files, RUN) == {**cursor, **method("Shipment", "getMain"), **method("Invoice", "getSid")}


def test_row_of_a_local_cursor(calls):
    files = {**TYPES, **run("x := v.inv.getSid();", "s Shipment;\ncursor c is select s.getMain() inv from dual;\nv c%rowtype;")}
    assert calls(files, RUN) == {**method("Shipment", "getMain"), **method("Invoice", "getSid")}


def test_loops_reuse_a_variable(calls):
    declare = "vShipments ShipmentList;\nr Depot;"
    code = "for r in (select Shipment(1) x from dual) loop\na := r.x.getSid();\nend loop;\nfor r in (select Invoice(1) y from dual) loop\na := r.y.getSid();\nend loop;\nfor r in 1 .. 3 loop\na := vShipments(r).getMain();\nend loop;\na := r.open();"
    files = {**TYPES, "ShipmentList.tps": "create type ShipmentList as table of Shipment;\n/\n", **run(code, declare)}
    constructors = {f"{name}.{extension}::{name}": 1.0 for name in ("Shipment", "Invoice") for extension in ("tps", "tpb")}
    assert calls(files, RUN) == {**constructors, **method("Shipment", "getSid", "getMain"), **method("Invoice", "getSid"), "?::Depot.open": 1.0}


def test_columns_of_nested_loops(calls):
    code = "for r in (select p.getMain() inv from dual) loop\nfor q in (select r.inv.getDepot() doc from dual) loop\nx := q.doc.getSid();\nend loop;\nend loop;"
    files = {**TYPES, **object_type("Invoice", "getSid", "getDepot Shipment"), **run(code, "p Shipment;")}
    assert calls(files, RUN) == {**method("Shipment", "getMain", "getSid"), **method("Invoice", "getDepot")}


def test_variables_of_an_adjacent_routine_are_not_visible(calls):
    files = {**TYPES, "report.pkb": package("Report", "v Shipment;\n", "function early(v Invoice) return number is begin return 1; end;" + routine("run", "x := v.getSid();"))}
    assert calls(files, RUN) == method("Shipment", "getSid")


def test_call_forms_without_parentheses(calls):
    files = {**TYPES, **run("v := new Invoice;\nopen c(1);", "v Invoice;\ncursor c(p number) is select 1 from dual;")}
    assert calls(files, RUN) == {"Invoice.tps::Invoice": 1.0, "Invoice.tpb::Invoice": 1.0, "report.pkb::run.c": 1.0}


def test_overloads_with_different_results(calls):
    files = {**TYPES, **specification("Stock", "function find(p number) return Shipment;", "function find(p varchar2) return Invoice;"), **run("x := Stock.find(1).getSid();")}
    assert calls(files, RUN) == {"stock.pks::Stock.find": 1.0} | {qn: 0.5 for name in ("Shipment", "Invoice") for qn in method(name, "getSid")}


def test_specification_and_body_write_a_type_differently(calls):
    files = {
        **TYPES,
        **specification("Stock", "function find return Invoice;", "function open return Depot;"),
        "stock.pkb": package("Stock", "function find return INVOICE is begin return null; end;\n", "function open return DEPOT is begin return null; end;\n"),
        **run("x := Stock.find().getSid();\ny := Stock.open().close();"),
    }
    assert calls(files, RUN) == {f"stock.{extension}::Stock.{name}": 1.0 for extension in ("pks", "pkb") for name in ("find", "open")} | method("Invoice", "getSid") | {"?::Depot.close": 1.0}


def test_reading_a_collection_is_no_call(calls):
    declare = "vNames Stock.TNames;\nvRow Stock.TRow;\nvOther Depot.TRow;\ntype TLocal is record (names Stock.TNames);\nvLocal TLocal;\nvOutside DepotList;"
    code = "x := gNames(1);\nx := Stock.gNames(1);\nx := vNames(1);\nx := vRow.names(1);\nx := vOther.names(1);\nx := vLocal.names(1);\nx := vNames.count + vNames.next(1);\ngNames(1) := 1;\nDepot.gNames(1) := 1;\nselect 1 into Depot.gNames(2) from dual;\nDepot.gNames.delete(1);\nvOutside.extend(1);"
    files = {**specification("Stock", "type TNames is table of varchar2(10);", "type TRow is record (names TNames);", "gNames TNames;"), **specification("Report", "gNames Stock.TNames;"), **run(code, declare)}
    assert calls(files, RUN) == {}


def test_table_alias_is_no_package(calls):
    files = {**TYPES, **run("select t.doc.getSid(), t.sid into a, b from tab t join tab2 u on u.doc.getSid() = 1;\nupdate tab w set a = 1 where w.doc.getSid() = 1;")}
    assert calls(files, RUN) == {qn: 0.5 for name in ("Shipment", "Invoice") for qn in method(name, "getSid")}


def test_column_of_a_cursor_loop_named_like_a_routine_is_no_call(calls):
    files = {"stock.pkb": package("Stock", routine("amount"), routine("read", "for r in (select amount from t) loop null; end loop;"))}
    assert calls(files, "stock.pkb::Stock.read") == {}


def test_parameter_of_a_forward_declaration_hides_nothing(calls):
    files = {"stock.pkb": package("Stock", "procedure early(amount number);\n", routine("amount"), routine("read", "x := amount(1);"))}
    assert calls(files, "stock.pkb::Stock.read") == {"stock.pkb::Stock.amount": 1.0}


def test_objects_of_oracle(calls):
    files = {**TYPES, **run("x := v.getSid();\nm.set_text('a');", "v xmltype;\nm sys.aq$_jms_text_message;")}
    assert calls(files, RUN) == {"?::xmltype.getSid": 1.0, "?::aq$_jms_text_message.set_text": 1.0}


def test_types_that_refer_to_themselves(calls):
    spec = specification("Stock", "subtype TA is TB;", "subtype TB is TA;", "gA gB%type;", "gB TA;", "type TNode is record (child TNode, inv Invoice);", "gNode TNode;")
    assert calls({**TYPES, **spec, **run("x := Stock.gNode.child.child.inv.getSid();")}, RUN) == method("Invoice", "getSid")
    assert calls({**TYPES, **spec, **run("x := Stock.gB.getSid();")}, RUN) == {qn: 0.5 for name in ("Shipment", "Invoice") for qn in method(name, "getSid")}


@pytest.mark.parametrize("code", [
    "constructor function Shipment return self as result is begin x := a(1); end;",
    "create or replace package body p is procedure run is begin x := \".\"(1); y := \"()\".\"<\"(1); end; end;",
    "create or replace package body p is procedure run is v \".\"; begin x := v.a(1); for i in loop null; end loop; end; end;",
    "create or replace package body p is type t is table of ; type u is record (); cursor c(",
    "create or replace package body p is procedure run is begin x := (1)(2).a(1); open (1); end; end;",
    "for",
])
def test_broken_code_does_no_harm(calls, code):
    calls({"p.pkb": code}, "p.pkb::p.run")
