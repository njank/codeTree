"""scripts/open_in_editor.py: which links are accepted and how the editor is called. The lookups in Windows itself are not covered here."""

from pathlib import Path

import pytest

from codetree.graph.store import GraphStore
from tests.test_graph_html import load_script

opener = load_script("open_in_editor")

CODE = r"C:\Program Files\Microsoft VS Code\Code.exe"
IDEA = r"C:\Program Files\JetBrains\bin\idea64.exe"


class TestLinks:
    def test_file_and_line(self):
        path, line = opener.parse_link("codetree://open?file=C:/git/all-db/Mic%20All.pkb&line=522")
        assert path.name == "Mic All.pkb"
        assert line == 522

    @pytest.mark.parametrize("line", ["", "&line=", "&line=-3", "&line=7;calc"])
    def test_bad_line_opens_the_top(self, line):
        assert opener.parse_link(f"codetree://open?file=C:/a.pkb{line}")[1] == 1

    @pytest.mark.parametrize("link", [
        "codetree://open",
        "https://open?file=C:/a.pkb",
        "codetree://open?file=//server/share/a.pkb",
        "codetree://open?file=%5C%5Cserver%5Cshare%5Ca.pkb",
        "codetree://open?file=C:%5C%5Cserver",
        "codetree://open?file=a.pkb",
    ])
    def test_refused(self, link):
        with pytest.raises(opener.OpenError):
            opener.parse_link(link)


def test_only_indexed_files(tmp_path):
    (tmp_path / "src").mkdir()
    for name in ("known.py", "unknown.py"):
        (tmp_path / "src" / name).write_text("x = 1\n")
    store = GraphStore(str(tmp_path))
    store.open()
    store.upsert_file("src/known.py", "sha", "py", False)
    store.close()
    assert opener.is_indexed(tmp_path / "src" / "known.py")
    assert not opener.is_indexed(tmp_path / "src" / "unknown.py")
    assert not opener.is_indexed(tmp_path.parent / "elsewhere.py")


class TestProgram:
    @pytest.mark.parametrize("programs, suffix, expected", [
        ({".pkb": CODE}, ".pkb", CODE),
        ({".pkb": r"C:\Tools\plsqldev.exe"}, ".pkb", r"C:\Tools\plsqldev.exe"),
        ({".txt": CODE}, ".pkb", CODE),
        ({}, ".pkb", "notepad.exe"),
        ({".js": r"C:\Windows\System32\wscript.exe", ".txt": CODE}, ".js", CODE),
        ({".py": IDEA}, ".py", IDEA),
    ])
    def test_default_of_the_user(self, programs, suffix, expected):
        assert opener.choose_program(suffix, programs.get) == expected

    @pytest.mark.parametrize("program, arguments", [
        (CODE, ["--goto", "a.pkb:5"]),
        (IDEA, ["--line", "5", "a.pkb"]),
        (r"C:\Notepad++\notepad++.exe", ["-n5", "a.pkb"]),
        (r"C:\Tools\unknown.exe", ["a.pkb"]),
    ])
    def test_line_argument(self, program, arguments):
        assert opener.command_for(program, Path("a.pkb"), 5) == [program, *arguments]
