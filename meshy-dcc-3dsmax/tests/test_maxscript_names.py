"""MAXScript does not compile a snippet that names something after one of its keywords.

There is no MAXScript outside 3ds Max, so the snippets are read as text here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
#: "Language Reserved Keywords" of the MAXScript help, and the two that structs brought later.
RESERVED = frozenset(
    """about and animate as at by case catch collect continue coordsys do else exit fn for from function global if in
    local macroscript mapped max not of off on or parameters persistent plugin private public rcmenu return rollout
    set struct then throw to tool try undo utility when where while with""".split()
)
_WORD = r"[A-Za-z_]\w*"
_MAXSCRIPT = re.compile(
    r"\b(?:fn|function)\s[^\n=]*=|\b(?:local|global)\s+\w+\s*(?:=|,|$)|\b(?:rollout|macroScript)\s+\w", re.I | re.M
)


def _plain(script: str) -> str:
    """*script* without comments and without what is in quotes."""
    return re.sub(
        r'@"[^"]*"|"(?:\\.|[^"\\])*"|/\*.*?\*/|--[^\n]*',
        lambda match: '""' if match.group().startswith(('"', "@")) else " ",
        script,
        flags=re.S,
    )


def _declared(rest: str) -> Iterator[str]:
    """The names in what follows ``local`` or ``global``: ``a, b = f (c, d), e``."""
    depth, start = 0, 0
    for place, letter in enumerate(rest + ","):
        depth += (letter in "([{") - (letter in ")]}")
        if letter == "," and depth <= 0:
            yield from re.findall(r"^\s*({})".format(_WORD), rest[start:place])
            start = place + 1


def names_given(script: str) -> List[str]:
    """Every name that *script* gives to a variable, a parameter, a function or a rollout."""
    text = _plain(script)
    names = []
    for match in re.finditer(r"\b(?:fn|function)\s+([^=]*)=", text, re.I):
        names += re.findall(_WORD, re.sub(r":\s*[^\s=]*", " ", match.group(1)))
    for match in re.finditer(r"\b(?:local|global)\s+([^\n]*)", text, re.I):
        names += _declared(match.group(1))
    for match in re.finditer(r"\bfor\s+({0}(?:\s*,\s*{0})*)\s*(?:=|in\b)".format(_WORD), text, re.I):
        names += re.findall(_WORD, match.group(1))
    names += re.findall(r"\b(?:rollout|struct|macroScript|utility|rcmenu|tool)\s+({})".format(_WORD), text, re.I)
    names += re.findall(r"(?<![.#\w])({})\s*[-+*/]?=(?!=)".format(_WORD), text)
    return names


def reserved_names(script: str) -> List[str]:
    return sorted({name for name in names_given(script) if name.lower() in RESERVED})


def _strings(tree: ast.AST) -> Iterator[Tuple[int, str]]:
    """The strings of a Python file with their lines, but not what only documents it."""
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skip.add(id(node.value))
        elif isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in node.values)
            yield node.lineno, "".join(part.value if isinstance(part, ast.Constant) else "x" for part in node.values)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.lineno, node.value


def _snippets() -> Iterator[Tuple[str, str]]:
    for path in sorted((ROOT / "src").rglob("*.py")):
        for line, text in _strings(ast.parse(path.read_text(encoding="utf-8"))):
            if _MAXSCRIPT.search(text):
                yield "{}:{}".format(path.relative_to(ROOT).as_posix(), line), text
    for folder in ("src", "packaging"):
        for path in sorted((ROOT / folder).rglob("*.ms")):
            yield path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8")


def test_no_snippet_names_something_after_a_keyword():
    snippets = dict(_snippets())

    for part in ("_animation_layers.py", "menu.py", "sidecar/bridge.py", "install.ms"):
        assert any(part in place for place in snippets), part
    assert {place: found for place, found in ((p, reserved_names(s)) for p, s in snippets.items()) if found} == {}


@pytest.mark.parametrize(
    "script, found",
    [
        ("fn f nodes = (\n    local on = 0\n    on += 1\n)", ["on"]),
        ("local a = f (1, 2), by, c", ["by"]),
        ("fn f nodes at = nodes", ["at"]),
        ("fn f n to:1 = n", ["to"]),
        ("function set n = n", ["set"]),
        ("for in = 1 to 3 do print 1", ["in"]),
        ("for i, of in list do print i", ["of"]),
        ("global Max", ["Max"]),
        ('rollout tool "x" ( on tool open do () )', ["tool"]),
        ("when = 3", ["when"]),
    ],
)
def test_a_keyword_used_as_a_name_is_found(script, found):
    assert reserved_names(script) == found


@pytest.mark.parametrize(
    "script",
    [
        'local text = "local on = 1" -- local at = 2',
        "on bridgeTimer tick do (x = on)",
        "at time f (with animate off (d.value = 1))",
        'for name in names do format "%\\n" name to:ss',
        "node.on = true",
        "if a == on and b >= c do return not a",
    ],
)
def test_a_keyword_in_its_own_place_is_fine(script):
    assert reserved_names(script) == []
