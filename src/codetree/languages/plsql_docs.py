"""Finds the sentence in a PL/SQL comment that says what a symbol is for.

Many comments start with a copyright line, the name of the routine or a title, and many hold nothing but that and the change history. Such text says nothing, so these symbols have no doc.
"""

import re

_REVISION = r"\$(?:rev|id|date|author|head|url|last)\w*\s*[:$]"
# Only the comment about a whole package or type has these.
HEADER_MARK = re.compile(rf"@headcom|{_REVISION}", re.I)
_MARKUP = re.compile(r"</?(?:a|b|br|code|em|font|h\d|hr|i|li|ol|p|pre|small|strong|table|td|th|tr|tt|u|ul)\b[^<>]*>|@headcom\b:?", re.I)
# "Function: inserts a row", "@function INSERT_ROW"
_LABEL = re.compile(
    r"^(?:@(?:function|procedure|package|type|description)\b[\s:]*"
    r"|(?:name|function|funktion|procedure|prozedur|package|type|method|description|beschreibung|purpose|zweck)\s*:\s*)",
    re.I,
)
# Tags, parameters and changes ("20110324 tr ALL-933: creation") go on until the next empty line.
_REST = re.compile(
    r"@\w|\d{6,9}\b|\d{4}-\d\d-\d\d\b|\d\d?\.\d\d?\.\d\d|yyyymmdd|\?{4}"
    r"|(?:in|out|input|output|params?|parameters?|returns?|return ?value|r(?:ü|ue)ckgabe(?:wert)?|history|changes|(?:ä|ae)nderungen)\s*:",
    re.I,
)
_NOTHING = re.compile(
    rf"copyright|{_REVISION}|^(?:author|autor|datum|date|file ?name)\s*:|;$"
    r"|^<?(?:\w+ )?\w*(?:description|beschreibung)>?$"
    r"|^(?:[gs]ets? value for|indicates if) column \w+(?: is true or false)?\.?$"
    r"|^(?:[a-z]+-\d+[\s,:]*)+(?:(?:begin|end|new|add|added|remove|removed|move|moved|change|changed|creation|created|erstellung)\b.*)?$",
    re.I,
)
# "Type definitions", "Private functions and procedures", ...
_TITLE = re.compile(
    r"(?:\W|\b(?:this|public|private|global|local|internal|external|forward|vorw\w*rts|package|types?|typen|constants?|konstanten?|variables?|variablen"
    r"|cursors?|exceptions?|functions?|funktionen|procedures?|prozeduren|methods?|members?|attributes?|constructors?"
    r"|definitions?|definitionen|declarations?|deklarationen|\w+(?:definitionen|deklarationen)|section|area|begin|end|start|of|for|and|und|or)\b)*",
    re.I,
)
_WORD = re.compile(r"[\w.$#\"]+\s*(?:\([^()]*\))?\s*:?")
# "NAME", "procedure NAME", "NAME(pnSid) - text", but not "NAME text"
_HEADING = re.compile(r"(?:(?:function|funktion|procedure|prozedur|cursor|package|type)\s+)?([\w$#]+)\s*(?:\([^()]*\)\s*)?(?:[:=\u2013\u2014-]+\s*|$)", re.I)
_SENTENCE_END = re.compile(r"(?:(?<=[^\W\d_]{3}[.!?])|(?<=\)[.!?]))\s(?=[A-ZÄÖÜ])")
_MAX_LENGTH = 300


def describe(comment: str, name: str) -> str:
    """First sentence about `name` in a comment, "" if there is none."""
    words: list[str] = []
    in_rest = False
    for line in _MARKUP.sub(" ", comment).splitlines():
        line = " ".join(line.split()).lstrip("/*#!>=~_+- ").rstrip("*/=~_+- ")
        line = _LABEL.sub("", line)
        in_rest = bool(line) and (in_rest or bool(_REST.match(line)))
        useless = in_rest or not line or _NOTHING.search(line)
        if not useless and not words:
            heading = _HEADING.match(line)
            if heading and heading[1].lower() == name.lower():
                line = line[heading.end() :]
            useless = _TITLE.fullmatch(line) or _WORD.fullmatch(line)
        if not useless:
            words.append(line)
        elif words:
            break
    text = " ".join(words)
    # A dot near the start mostly belongs to an abbreviation.
    ends = (match.start() for match in _SENTENCE_END.finditer(text) if match.start() > 24)
    text = text[: next(ends, None)]
    return text if len(text) <= _MAX_LENGTH else text[:_MAX_LENGTH].rsplit(" ", 1)[0] + " ..."
