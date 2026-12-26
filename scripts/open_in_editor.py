#!/usr/bin/env python3
"""Open a source file, at a line, in the program the user has set as default for its type (Windows).

This is the other end of the file links in the code graph viewer. A web page cannot start programs, it can only follow links whose scheme is registered. Register codetree:// once per user, no administrator rights needed:

    python scripts/open_in_editor.py --register
    python scripts/open_in_editor.py --unregister

A link looks like codetree://open?file=C:/git/my-repo/src/orders.pkb&line=522

Any web page can send such links, so only files that codetree has indexed are opened: the file has to be listed in the .codetree/graph.db of its repo. They are handed to an editor, never executed: if the default program of a file type may run the file (Python, JavaScript, Ruby) and is no known editor, the default program for .txt is used, as it is for file types without a default program.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCHEME = "codetree"
CLASS_KEY = rf"Software\Classes\{SCHEME}"

# How editors take a line number. Every other program gets only the file.
LINE_ARGUMENTS = {
    **dict.fromkeys(("code", "code - insiders", "vscodium", "cursor", "windsurf"), ("--goto", "{file}:{line}")),
    **dict.fromkeys(
        ("idea", "idea64", "pycharm", "pycharm64", "webstorm64", "datagrip64", "phpstorm64", "goland64", "clion64", "rider64", "rubymine64", "rustrover64"),
        ("--line", "{line}", "{file}"),
    ),
    **dict.fromkeys(("sublime_text", "zed"), ("{file}:{line}",)),
    **dict.fromkeys(("gvim", "emacsclientw", "runemacs"), ("+{line}", "{file}")),
    "notepad++": ("-n{line}", "{file}"),
    "geany": ("--line={line}", "{file}"),
}

# The default program of these types is often not an editor but runs or plays the file.
RISKY_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".rb"}


class OpenError(Exception):
    pass


def parse_link(link: str) -> tuple[Path, int]:
    parts = urlsplit(link)
    query = parse_qs(parts.query)
    if parts.scheme != SCHEME or not query.get("file"):
        raise OpenError(f"Not a {SCHEME} link: {link}")
    file = query["file"][0]
    # Checked before the path is touched: looking at \\server\share would already send the user's credentials there.
    if not re.match(r"[A-Za-z]:[\\/](?![\\/])", file):
        raise OpenError(f"Not a local file: {file}")
    line = query.get("line", ["1"])[0]
    return Path(file).resolve(), int(line) if line.isdecimal() else 1


def is_indexed(path: Path) -> bool:
    """Whether codetree lists the file in the graph of the repo it belongs to."""
    for folder in path.parents:
        db = folder / ".codetree" / "graph.db"
        if db.is_file():
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                return conn.execute("SELECT 1 FROM files WHERE file_path = ?", (path.relative_to(folder).as_posix(),)).fetchone() is not None
    return False


def default_program(suffix: str) -> str | None:
    """Path of the program Windows opens a file type with; None without a default or if it is a Store app without a path."""
    import ctypes
    from ctypes import wintypes

    ignore_unknown, executable = 0x400, 2  # ASSOCF_INIT_IGNOREUNKNOWN, ASSOCSTR_EXECUTABLE
    query = ctypes.windll.shlwapi.AssocQueryStringW
    query.argtypes = [wintypes.DWORD, ctypes.c_int, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query.restype = ctypes.HRESULT
    buffer = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD(len(buffer))
    try:
        query(ignore_unknown, executable, suffix, None, buffer, ctypes.byref(size))
    except OSError:
        return None
    return buffer.value or None


def program_name(program: str) -> str:
    return re.split(r"[\\/]", program)[-1].lower().removesuffix(".exe")


def choose_program(suffix: str, lookup=default_program) -> str:
    program = lookup(suffix)
    if program and (suffix.lower() not in RISKY_SUFFIXES or program_name(program) in LINE_ARGUMENTS):
        return program
    return lookup(".txt") or "notepad.exe"


def command_for(program: str, path: Path, line: int) -> list[str]:
    arguments = LINE_ARGUMENTS.get(program_name(program), ("{file}",))
    return [program, *(argument.format(file=path, line=line) for argument in arguments)]


def open_link(link: str) -> None:
    path, line = parse_link(link)
    if not is_indexed(path):
        raise OpenError(f"codetree has not indexed this file:\n{path}")
    if not path.is_file():
        raise OpenError(f"The file does not exist any more:\n{path}")
    subprocess.Popen(command_for(choose_program(path.suffix), path, line))


def register() -> None:
    import winreg

    python = Path(getattr(sys, "_base_executable", "") or sys.executable)
    windowless = python.with_name("pythonw.exe")
    command = f'"{windowless if windowless.is_file() else python}" "{Path(__file__).resolve()}" "%1"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CLASS_KEY) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:codetree source file")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(key, r"shell\open\command") as command_key:
            winreg.SetValueEx(command_key, "", 0, winreg.REG_SZ, command)
    print(f"{SCHEME}:// links now run {command}")
    program = choose_program(".pkb")
    print(f"PL/SQL files open with {program}{'' if program_name(program) in LINE_ARGUMENTS else ' (without jumping to the line)'}")


def unregister() -> None:
    import winreg

    for key in (rf"{CLASS_KEY}\shell\open\command", rf"{CLASS_KEY}\shell\open", rf"{CLASS_KEY}\shell", CLASS_KEY):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass
    print(f"{SCHEME}:// links are no longer registered")


def main(argv: list[str]) -> int:
    if sys.platform != "win32":
        print("Opening files from the viewer is only implemented for Windows. Elsewhere choose VS Code in the viewer's menu.", file=sys.stderr)
        return 1
    if argv == ["--register"]:
        register()
    elif argv == ["--unregister"]:
        unregister()
    elif len(argv) == 1 and argv[0].startswith(f"{SCHEME}:"):
        try:
            open_link(argv[0])
        except (OpenError, OSError, sqlite3.Error) as error:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, str(error), "codetree", 0x30)
            return 1
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
