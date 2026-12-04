#!/usr/bin/env python3
"""Build the static copy of the AI for Science Congress 2026 site.

The congress site is written in PHP (shared top bar / side bar / footer pulled
in with ``include`` plus a few empty-string switches). GitHub Pages only serves
static files, so this script

1. renders every PHP page to plain HTML,
2. rewrites links so the site works under ``/ai-for-science/2026/`` instead of
   ``https://ieee-ai-for-science.org/2026/`` (``x.php`` -> ``x.html``, absolute
   links to the old address -> relative links),
3. copies every other file (images, PDFs, CSS ...) unchanged.

Usage (from the repository root)::

    python3 scripts/build_ai_for_science.py /path/to/2026_xxxx.tar.gz
    python3 scripts/build_ai_for_science.py /path/to/2026.zip
    python3 scripts/build_ai_for_science.py /path/to/extracted/2026

Every run brings the output folder ``docs/ai-for-science/2026`` in line with the
source: changed files are rewritten, files no longer in the source are removed,
everything else is left untouched. Edit the PHP source and rebuild rather than
editing the output.
The PHP is run by a small interpreter inside this script. It knows only the
PHP the site actually uses (includes, variables, if / foreach / while,
functions, and the handful of built-in functions listed as ``fn_...`` below,
enough to build the committee tables from their CSV files). Anything else stops
the build with an error instead of producing a wrong page.
"""

from __future__ import annotations

import argparse
import bisect
import functools
import inspect
import json
import posixpath
import re
import stat
import sys
import tarfile
import zipfile
from collections import Counter, defaultdict
from html import escape, unescape
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / "docs" / "ai-for-science" / "2026"

# Where the PHP site lives today. Links to this address become relative links.
ORIGIN_HOSTS = {"ieee-ai-for-science.org", "www.ieee-ai-for-science.org"}
ORIGIN_BASE = "https://ieee-ai-for-science.org"
ORIGIN_ROOT = "/2026/"

# Developer files that are not part of the website.
SKIP_DIR_NAMES = {"__pycache__"}
SKIP_SUFFIXES = {".pyc"}
SKIP_PREFIXES = ("helloispa/tests/", "helloispa/docs/")
SKIP_FILES = {"helloispa/README.md"}

# A static page that shares its name with a rendered PHP page (cfp.html next to
# cfp.php) keeps its content but moves to cfp<suffix>.
STATIC_TWIN_SUFFIX = ".static.html"

# Scripts and feeds hold URLs that the browser resolves against the page that
# loads them, not against the file itself.
DOCUMENT_OF = {"helloispa/src/data/conference.js": "helloispa/index.html"}

HTML_SUFFIXES = (".html", ".htm")
TEXT_SUFFIXES = (".js", ".cjs", ".css", ".xml", ".json", ".svg", ".txt", ".md")
NON_LINK_SCHEMES = ("#", "mailto:", "tel:", "javascript:", "data:", "about:", "blob:")


class BuildError(Exception):
    pass


# --------------------------------------------------------------------------
# Reading the source (a folder, .tar.gz or .zip), without ever extracting to disk
# --------------------------------------------------------------------------


def check_rel(rel: str) -> str:
    parts = rel.split("/")
    if rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise BuildError(f"unsafe path in source: {rel!r}")
    return rel


class DirSource:
    def __init__(self, root: Path):
        entries = [p for p in root.iterdir() if p.name != ".DS_Store"]
        if len(entries) == 1 and entries[0].is_dir():
            root = entries[0]
        self.root = root
        self.files = sorted(
            check_rel(p.relative_to(root).as_posix())
            for p in root.rglob("*")
            if p.is_file() and not p.is_symlink()
        )

    def read(self, rel: str) -> bytes:
        return (self.root / rel).read_bytes()


class TarSource:
    def __init__(self, path: Path):
        self.tar = tarfile.open(path)
        members = [m for m in self.tar.getmembers() if m.isfile()]
        tops = {m.name.split("/", 1)[0] for m in members}
        strip = len(tops) == 1 and all("/" in m.name for m in members)
        self.members = {}
        for m in members:
            rel = m.name.split("/", 1)[1] if strip else m.name
            self.members[check_rel(rel)] = m
        self.files = sorted(self.members)

    def read(self, rel: str) -> bytes:
        return self.tar.extractfile(self.members[rel]).read()


class ZipSource:
    def __init__(self, path: Path):
        self.zip = zipfile.ZipFile(path)
        infos = []
        for info in self.zip.infolist():
            is_link = (info.external_attr >> 16) & 0o170000 == 0o120000
            if info.is_dir() or is_link or info.filename.startswith("__MACOSX/"):
                continue  # __MACOSX holds Finder metadata, not site files
            if not info.filename.isascii() and not info.flag_bits & 0x800:
                raise BuildError(f"file name in an unknown encoding in the zip: {info.filename!r}")
            infos.append(info)
        tops = {i.filename.split("/", 1)[0] for i in infos}
        strip = len(tops) == 1 and all("/" in i.filename for i in infos)
        self.members = {}
        for info in infos:
            rel = info.filename.split("/", 1)[1] if strip else info.filename
            self.members[check_rel(rel)] = info
        self.files = sorted(self.members)

    def read(self, rel: str) -> bytes:
        return self.zip.read(self.members[rel])


def open_source(path: Path):
    if path.is_dir():
        return DirSource(path)
    if path.is_file():
        return ZipSource(path) if zipfile.is_zipfile(path) else TarSource(path)
    raise BuildError(f"source not found: {path}")


def is_skipped(rel: str) -> bool:
    parts = rel.split("/")
    return (
        any(p.startswith(".") or p in SKIP_DIR_NAMES for p in parts)
        or rel.endswith(tuple(SKIP_SUFFIXES))
        or rel.startswith(SKIP_PREFIXES)
        or rel in SKIP_FILES
    )


# --------------------------------------------------------------------------
# PHP rendering: an interpreter for the small part of PHP the site uses
# --------------------------------------------------------------------------
#
# Text is handled as "byte strings": every character stands for one byte of the
# source file (see Site.text), exactly like a PHP string.

PHP_OPEN = re.compile(r"<\?(?:php(?=\s)|=)")
PHP_TOKEN = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<comment>(?://|\#)(?:(?!\?>)[^\n])*|/\*.*?\*/)
    | (?P<close>\?>(?:\r?\n)?)
    | (?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\$])*")
    | (?P<var>\$[A-Za-z_]\w*)
    | (?P<num>\d+(?![\w.]))
    | (?P<word>[A-Za-z_]\w*)
    | (?P<op>===|!==|=>|\?\?|&&|\|\||\.=|[=!?:;,.()\[\]{}&|])
    """,
    re.S | re.X,
)
INCLUDE_WORDS = {"include", "include_once", "require", "require_once"}
PHP_CASTS = {"string", "int", "integer", "bool", "boolean", "float", "double", "array", "object"}
PHP_STATEMENT_WORDS = {
    "else", "elseif", "endif", "endforeach", "endwhile", "endfor", "endswitch", "for", "switch",
    "do", "class", "try", "throw", "global", "static", "namespace", "use", "unset", "print",
    "goto", "declare", "const", "interface", "trait", "abstract", "final",
}
ENT_QUOTES, ENT_SUBSTITUTE = 3, 8
PHP_CONSTANTS = {"ENT_QUOTES": ENT_QUOTES, "ENT_SUBSTITUTE": ENT_SUBSTITUTE, "ENT_HTML401": 0}

DQ_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "v": "\x0b", "e": "\x1b", "f": "\x0c",
              "\\": "\\", "$": "$", '"': '"'}
DQ_ESCAPE = re.compile(r"""\\(?:(?P<c>[ntrvef\\$"])|x(?P<x>[0-9A-Fa-f]{1,2})|(?P<o>[0-7]{1,3})|(?P<u>u\{))""")
INT_KEY = re.compile(r"0|-?[1-9]\d{0,17}")
PHP_SPACE = " \t\n\x0b\x0c\r"  # isspace() in the C locale
PHP_DIGITS = "0123456789"
ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}

# Regular expressions: only patterns built from these pieces, where PCRE and
# Python behave the same.
PCRE_ATOM = re.compile(r"\\s|\\x[0-9A-Fa-f]{2}|[\^$+*?]|(?P<literal>[A-Za-z0-9 ,;:_-])|(?P<other>.)", re.S)
PCRE_SPACE = r"[\t\n\x0b\x0c\r ]"
PCRE_SPACE_UNICODE = (  # \s under the /u modifier
    "[\\t\\n\\x0b\\x0c\\r \\x85\\xa0\\u1680\\u180e\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]"
)


def php_string(literal: str, where: str) -> str:
    body = literal[1:-1]
    if literal[0] == "'":
        return re.sub(r"\\([\\'])", r"\1", body)

    def repl(m):
        if m.group("c"):
            return DQ_ESCAPES[m.group("c")]
        if m.group("x"):
            return chr(int(m.group("x"), 16))
        if m.group("o"):
            return chr(int(m.group("o"), 8) & 0xFF)
        raise BuildError(f"{where}: unsupported escape in PHP string {literal!r}")

    return DQ_ESCAPE.sub(repl, body)


def php_htmlspecialchars(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#039;")
    )


def php_lex(text: str, rel: str):
    """Split a PHP file into (kind, text, line) tokens. Everything outside
    <?php ... ?> becomes an 'html' token: to PHP it is text to print."""
    newlines = [m.start() for m in re.finditer("\n", text)]

    def line_of(pos):
        return bisect.bisect_left(newlines, pos) + 1

    tokens, pos = [], 0
    while pos < len(text):
        opening = PHP_OPEN.search(text, pos)
        if not opening:
            tokens.append(("html", text[pos:], line_of(pos)))
            break
        if opening.start() > pos:
            tokens.append(("html", text[pos:opening.start()], line_of(pos)))
        pos = opening.end()
        if opening.group().endswith("="):  # <?= x ?> is "echo x;"
            tokens.append(("word", "echo", line_of(pos)))
        while pos < len(text):
            m = PHP_TOKEN.match(text, pos)
            line = line_of(pos)
            if not m:
                raise BuildError(f"{rel}:{line}: unsupported PHP near {text[pos:pos + 60]!r}")
            pos = m.end()
            if m.lastgroup == "close":  # ?> also ends the statement
                tokens.append(("op", ";", line))
                break
            if m.lastgroup not in ("ws", "comment"):
                tokens.append((m.lastgroup, m.group(), line))
    return tokens


class PhpParser:
    """Tokens -> a tree of statements. Unknown syntax is an error, never a guess."""

    BINARY_LEVELS = (("||",), ("&&",), ("|",), ("===", "!=="), (".",))  # loosest first

    def __init__(self, tokens, rel: str):
        self.toks = tokens
        self.pos = 0
        self.rel = rel

    # -- token helpers -----------------------------------------------------

    def peek(self, ahead: int = 0):
        i = self.pos + ahead
        if i < len(self.toks):
            return self.toks[i]
        return ("eof", "end of file", self.toks[-1][2] if self.toks else 1)

    def take(self):
        tok = self.peek()
        self.pos += 1
        return tok

    def fail(self, what: str, tok=None):
        tok = tok or self.peek()
        raise BuildError(f"{self.rel}:{tok[2]}: unsupported PHP: {what}")

    def is_op(self, value: str, ahead: int = 0) -> bool:
        tok = self.peek(ahead)
        return tok[0] == "op" and tok[1] == value

    def is_word(self, *values: str) -> bool:
        tok = self.peek()
        return tok[0] == "word" and tok[1].lower() in values

    def expect_op(self, value: str):
        if not self.is_op(value):
            self.fail(f"expected {value!r} but found {self.peek()[1][:40]!r}")
        return self.take()

    def end_statement(self):
        if self.peek()[0] != "eof":
            self.expect_op(";")

    # -- statements --------------------------------------------------------

    def program(self):
        nodes = self.statements(())
        if self.peek()[0] != "eof":
            self.fail(f"unexpected {self.peek()[1][:40]!r}")
        return nodes

    def statements(self, stop_words):
        nodes = []
        while True:
            if self.peek()[0] == "eof" or self.is_op("}") or (stop_words and self.is_word(*stop_words)):
                return nodes
            node = self.statement()
            if node is not None:
                nodes.append(node)

    def body(self):
        node = self.statement()
        return [] if node is None else [node]

    def statement(self):
        kind, value, line = tok = self.peek()
        if kind == "html":
            self.take()
            return ("html", value)
        if kind == "op" and value == ";":
            self.take()
            return None
        if kind == "op" and value == "{":
            self.take()
            nodes = self.statements(())
            self.expect_op("}")
            return ("block", nodes)
        if kind == "word":
            word = value.lower()
            if word == "if":
                return self.if_statement()
            if word == "foreach":
                return self.foreach_statement()
            if word == "while":
                self.take()
                cond = self.condition()
                if self.is_op(":"):
                    self.fail("while (...): ... endwhile")
                return ("while", cond, self.body(), line)
            if word == "function" and self.peek(1)[0] == "word":
                self.take()
                name = self.take()[1]
                return ("function", name, self.parameters(), self.function_body(), line)
            if word == "return":
                self.take()
                result = None if self.is_op(";") or self.peek()[0] == "eof" else self.expression()
                self.end_statement()
                return ("return", result, line)
            if word in ("continue", "break"):
                self.take()
                self.end_statement()
                return (word, line)
            if word == "echo":
                self.take()
                items = [self.expression()]
                while self.is_op(","):
                    self.take()
                    items.append(self.expression())
                self.end_statement()
                return ("echo", items, line)
            if word in ("exit", "die"):
                self.take()
                if self.is_op("("):
                    self.take()
                    self.expect_op(")")
                self.end_statement()
                return ("exit", line)
            if word in INCLUDE_WORDS:
                self.take()
                target = self.expression()
                self.end_statement()
                return ("include", word, target, line)
            if word in PHP_STATEMENT_WORDS:
                self.fail(f"'{value}' here", tok)
        node = self.expression()
        self.end_statement()
        return ("expr", node, line)

    def condition(self):
        self.expect_op("(")
        node = self.expression()
        self.expect_op(")")
        return node

    def if_statement(self):
        line = self.take()[2]
        cond = self.condition()
        if self.is_op(":"):  # if (...): ... elseif (...): ... else: ... endif;
            self.take()
            stops = ("elseif", "else", "endif")
            branches, otherwise = [(cond, self.statements(stops))], []
            while True:
                if self.is_word("elseif"):
                    self.take()
                    cond = self.condition()
                    self.expect_op(":")
                    branches.append((cond, self.statements(stops)))
                elif self.is_word("else"):
                    self.take()
                    self.expect_op(":")
                    otherwise = self.statements(("endif",))
                    stops = ("endif",)
                elif self.is_word("endif"):
                    self.take()
                    self.end_statement()
                    return ("if", branches, otherwise, line)
                else:
                    self.fail("'if' without 'endif'")
        branches, otherwise = [(cond, self.body())], []
        while self.is_word("elseif"):
            self.take()
            cond = self.condition()
            branches.append((cond, self.body()))
        if self.is_word("else"):
            self.take()
            otherwise = self.body()
        return ("if", branches, otherwise, line)

    def foreach_statement(self):
        line = self.take()[2]
        self.expect_op("(")
        subject = self.expression()
        if not self.is_word("as"):
            self.fail("foreach without 'as'")
        self.take()
        key, item = None, self.loop_variable()
        if self.is_op("=>"):
            self.take()
            key, item = item, self.loop_variable()
        self.expect_op(")")
        if self.is_op(":"):
            self.take()
            nodes = self.statements(("endforeach",))
            if not self.is_word("endforeach"):
                self.fail("'foreach' without 'endforeach'")
            self.take()
            self.end_statement()
        else:
            nodes = self.body()
        return ("foreach", subject, key, item, nodes, line)

    def loop_variable(self):
        tok = self.take()
        if tok[0] != "var":
            self.fail("foreach into anything but a plain variable", tok)
        return tok[1]

    def parameters(self):
        self.expect_op("(")
        params = []
        while not self.is_op(")"):
            by_ref = self.is_op("&")
            if by_ref:
                self.take()
            tok = self.take()
            if tok[0] != "var":
                self.fail("typed parameters", tok)
            params.append((tok[1], by_ref))
            if not self.is_op(")"):
                self.expect_op(",")  # a default value ends up here
        self.take()
        return params

    def function_body(self):
        self.expect_op("{")
        nodes = self.statements(())
        self.expect_op("}")
        return nodes

    # -- expressions -------------------------------------------------------

    def expression(self):
        left = self.ternary()
        if self.is_op("=") or self.is_op(".="):
            op = self.take()
            if left[0] not in ("var", "index"):
                self.fail("this assignment", op)
            return ("assign", op[1], left, self.expression(), op[2])
        return left

    def ternary(self):
        cond = self.coalesce()
        if not self.is_op("?"):
            return cond
        tok = self.take()
        if self.is_op(":"):
            self.fail("the short form '?:'", tok)
        yes = self.expression()
        self.expect_op(":")
        no = self.coalesce()
        if self.is_op("?"):
            self.fail("nested '? :' without parentheses")
        return ("ternary", cond, yes, no)

    def coalesce(self):
        left = self.binary(0)
        if self.is_op("??"):
            self.take()
            return ("coalesce", left, self.coalesce())
        return left

    def binary(self, level: int):
        if level == len(self.BINARY_LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek()[0] == "op" and self.peek()[1] in self.BINARY_LEVELS[level]:
            op = self.take()
            left = ("binary", op[1], left, self.binary(level + 1), op[2])
        return left

    def unary(self):
        tok = self.peek()
        if self.is_op("!"):
            self.take()
            return ("not", self.unary())
        if self.is_op("(") and self.peek(1)[0] == "word" and self.is_op(")", 2) \
                and self.peek(1)[1].lower() in PHP_CASTS:
            if self.peek(1)[1].lower() != "string":
                self.fail(f"({self.peek(1)[1]}) cast", tok)
            self.pos += 3
            return ("string", self.unary(), tok[2])
        node = self.primary()
        while self.is_op("["):
            tok = self.take()
            if self.is_op("]"):
                self.take()
                node = ("index", node, None, tok[2])
            else:
                key = self.expression()
                self.expect_op("]")
                node = ("index", node, key, tok[2])
        return node

    def primary(self):
        kind, value, line = tok = self.take()
        if kind == "var":
            return ("var", value, line)
        if kind == "str":
            return ("value", php_string(value, f"{self.rel}:{line}"))
        if kind == "num":
            return ("value", int(value))
        if kind == "op" and value == "(":
            node = self.expression()
            self.expect_op(")")
            return node
        if kind == "op" and value == "[":
            items = []
            while not self.is_op("]"):
                item = self.expression()
                if self.is_op("=>"):
                    self.take()
                    items.append((item, self.expression()))
                else:
                    items.append((None, item))
                if not self.is_op("]"):
                    self.expect_op(",")
            self.take()
            return ("array", items, line)
        if kind == "word":
            word = value.lower()
            if word == "function":
                params = self.parameters()
                if self.is_word("use"):
                    self.fail("closure with 'use'")
                return ("closure", params, self.function_body())
            if word == "isset":
                self.expect_op("(")
                targets = [self.expression()]
                while self.is_op(","):
                    self.take()
                    targets.append(self.expression())
                self.expect_op(")")
                return ("isset", targets)
            if self.is_op("("):
                self.take()
                args = []
                while not self.is_op(")"):
                    args.append(self.expression())
                    if not self.is_op(")"):
                        self.expect_op(",")
                self.take()
                return ("call", value, args, line)
            if value == "__DIR__":
                return ("dir",)
            if word in ("true", "false", "null"):
                return ("value", {"true": True, "false": False, "null": None}[word])
            if value in PHP_CONSTANTS:
                return ("value", PHP_CONSTANTS[value])
        self.fail(f"{value[:40]!r} here", tok)


class PhpArray:
    """PHP's array: an ordered map that is also used as a list."""

    __slots__ = ("items", "next_index")

    def __init__(self, values=()):
        self.items = dict(enumerate(values))
        self.next_index = len(self.items)

    def set(self, key, value):
        self.items[key] = value
        if isinstance(key, int) and key >= self.next_index:
            self.next_index = key + 1

    def push(self, value):
        self.set(self.next_index, value)

    def values(self):
        return list(self.items.values())


class PhpCell:
    """A variable. Passing by reference hands over the cell itself."""

    __slots__ = ("v",)

    def __init__(self, v=None):
        self.v = v


class PhpFunction:
    __slots__ = ("name", "params", "body", "file")

    def __init__(self, name, params, body, file):
        self.name, self.params, self.body, self.file = name, params, body, file


class PhpFrame:
    __slots__ = ("vars", "file", "depth")

    def __init__(self, variables, file, depth=0):
        self.vars, self.file, self.depth = variables, file, depth


class PhpFileHandle:
    __slots__ = ("lines", "pos")

    def __init__(self, lines):
        self.lines, self.pos = lines, 0


class _PhpReturn(Exception):
    def __init__(self, value):
        self.value = value


class _PhpContinue(Exception):
    pass


class _PhpBreak(Exception):
    pass


class _PhpExit(Exception):
    pass


def php_copy(value):
    """Arrays are values in PHP: assigning one makes a copy."""
    if isinstance(value, PhpArray):
        clone = PhpArray()
        clone.items = {k: php_copy(v) for k, v in value.items.items()}
        clone.next_index = value.next_index
        return clone
    return value


def php_key(value, where: str):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if value is None:
        return ""
    if isinstance(value, str):
        return int(value) if INT_KEY.fullmatch(value) else value
    raise BuildError(f"{where}: unsupported array key")


def php_str(value, where: str) -> str:
    if isinstance(value, str):
        return value
    if value is None or value is False:
        return ""
    if value is True:
        return "1"
    if isinstance(value, int):
        return str(value)
    raise BuildError(f"{where}: this value cannot be used as text")


def php_truthy(value) -> bool:
    if isinstance(value, PhpArray):
        return bool(value.items)
    if isinstance(value, str):
        return value not in ("", "0")
    return bool(value)


def php_identical(a, b, where: str) -> bool:
    if isinstance(a, PhpArray) and isinstance(b, PhpArray):
        raise BuildError(f"{where}: comparing two arrays is not supported")
    return type(a) is type(b) and a == b


def php_strnatcmp(a: str, b: str, fold_case: bool) -> int:
    """strnatcmp() / strnatcasecmp(): "natural order", byte by byte like PHP."""
    if not a or not b:
        return (len(a) > len(b)) - (len(a) < len(b))
    la, lb = len(a), len(b)
    ia = ib = 0
    leading = True
    while True:
        ca = a[ia] if ia < la else "\0"
        cb = b[ib] if ib < lb else "\0"
        if leading:  # leading zeros do not count
            while ca == "0" and ia + 1 < la and a[ia + 1] in PHP_DIGITS:
                ia += 1
                ca = a[ia]
            while cb == "0" and ib + 1 < lb and b[ib + 1] in PHP_DIGITS:
                ib += 1
                cb = b[ib]
            leading = False
        while ca in PHP_SPACE:  # white space does not count
            ia += 1
            ca = a[ia] if ia < la else "\0"
        while cb in PHP_SPACE:
            ib += 1
            cb = b[ib] if ib < lb else "\0"
        if ca in PHP_DIGITS and cb in PHP_DIGITS:  # compare two numbers
            fractional = ca == "0" or cb == "0"
            bias = 0
            while True:
                da = ia < la and a[ia] in PHP_DIGITS
                db = ib < lb and b[ib] in PHP_DIGITS
                if not da and not db:
                    break
                if not da:
                    return -1
                if not db:
                    return 1
                if a[ia] != b[ib]:
                    diff = -1 if a[ia] < b[ib] else 1
                    if fractional:
                        return diff
                    bias = bias or diff
                ia += 1
                ib += 1
            if bias:
                return bias
            if ia == la and ib == lb:
                return 0
            if ia == la:
                return -1
            if ib == lb:
                return 1
            ca, cb = a[ia], b[ib]
        if fold_case:
            ca = ca.upper() if "a" <= ca <= "z" else ca
            cb = cb.upper() if "a" <= cb <= "z" else cb
        if ca != cb:
            return -1 if ca < cb else 1
        ia += 1
        ib += 1
        if ia >= la and ib >= lb:
            return 0
        if ia >= la:
            return -1
        if ib >= lb:
            return 1


def php_csv_fields(line: str, where: str) -> list:
    """One line the way fgetcsv($handle, 0, ',', '"', '') reads it."""
    def chop(text):
        for ending in ("\r\n", "\n", "\r"):
            if text.endswith(ending):
                return text[: -len(ending)]
        return text

    line = chop(line)
    if line == "":
        return [None]  # PHP: a blank line is one null field
    fields, pos = [], 0
    while True:
        start = pos
        while start < len(line) and line[start] in PHP_SPACE:
            start += 1
        if line.startswith('"', start):
            pos, parts = start + 1, []
            while True:
                quote_at = line.find('"', pos)
                if quote_at < 0:
                    raise BuildError(f"{where}: a quoted CSV field that runs over several lines is not supported")
                if line.startswith('""', quote_at):
                    parts.append(line[pos:quote_at + 1])
                    pos = quote_at + 2
                else:
                    parts.append(line[pos:quote_at])
                    pos = quote_at + 1
                    break
            comma = line.find(",", pos)
            if (line[pos:] if comma < 0 else line[pos:comma]) != "":
                raise BuildError(f"{where}: text after the closing quote of a CSV field is not supported")
            fields.append("".join(parts))
        else:
            comma = line.find(",", pos)
            fields.append(chop(line[pos:]) if comma < 0 else line[pos:comma])
        if comma < 0:
            return fields
        pos = comma + 1


class PhpRenderer:
    """Renders one PHP file the way the web server would for a direct request."""

    # What __DIR__ starts with. The real folder on the server is unknown, so a
    # page that prints such a path cannot be rendered (checked in render_page).
    FS_ROOT = "/__congress_site__"
    BY_REFERENCE = {"usort": (0,), "natcasesort": (0,), "end": (0,), "array_pop": (0,)}

    def __init__(self, site: "Site"):
        self.site = site
        self.included: set[str] = set()
        self.missing: list[str] = []
        self.data_files: set[str] = set()
        self.redirects: dict[str, str] = {}
        self._programs: dict[str, list] = {}
        self._signatures: dict[str, inspect.Signature] = {}

    def render_page(self, rel: str) -> str:
        self.page = rel
        self.cwd = posixpath.dirname(rel)
        self.functions: dict[str, PhpFunction] = {}
        self.declared: set[int] = set()
        self.page_included: set[str] = set()
        self.out: list[str] = []
        self.calls = 0
        self.redirects.pop(rel, None)
        try:
            self.run_file(rel, PhpFrame({}, rel))
        except (_PhpExit, _PhpReturn):
            pass
        except (_PhpContinue, _PhpBreak):
            raise BuildError(f"{rel}: 'continue' or 'break' outside a loop") from None
        except RecursionError:
            raise BuildError(f"{rel}: the PHP code nests too deeply") from None
        text = "".join(self.out)
        if self.FS_ROOT in text:
            raise BuildError(f"{rel}: the page prints a folder name of the web server, which is not known here")
        if rel in self.redirects and text.strip():
            raise BuildError(f"{rel}: the page both prints content and redirects")
        return text

    # -- running statements ------------------------------------------------

    def where(self, frame: PhpFrame, line: int) -> str:
        return f"{frame.file}:{line}"

    def program(self, rel: str):
        if rel not in self._programs:
            self._programs[rel] = PhpParser(php_lex(self.site.text(rel), rel), rel).program()
        return self._programs[rel]

    def run_file(self, rel: str, frame: PhpFrame, depth: int = 0) -> None:
        if depth > 10:
            raise BuildError(f"{rel}: includes nested too deeply")
        program = self.program(rel)
        for node in program:  # PHP declares a file's functions before running it
            if node[0] == "function":
                if id(node) in self.declared:
                    raise BuildError(f"{rel}:{node[4]}: function {node[1]}() is declared twice")
                self.declare(node, rel)
        self.block(program, PhpFrame(frame.vars, rel, depth))

    def declare(self, node, rel: str) -> None:
        name = node[1].lower()
        if name in self.functions or hasattr(self, "fn_" + name):
            raise BuildError(f"{rel}:{node[4]}: function {node[1]}() is declared twice")
        self.functions[name] = PhpFunction(node[1], node[2], node[3], rel)
        self.declared.add(id(node))

    def block(self, nodes, frame: PhpFrame) -> None:
        for node in nodes:
            self.execute(node, frame)

    def execute(self, node, frame: PhpFrame) -> None:
        kind = node[0]
        if kind == "html":
            self.out.append(node[1])
        elif kind == "echo":
            for item in node[1]:
                self.out.append(php_str(self.value(item, frame), self.where(frame, node[2])))
        elif kind == "expr":
            self.value(node[1], frame)
        elif kind == "if":
            for cond, nodes in node[1]:
                if php_truthy(self.value(cond, frame)):
                    self.block(nodes, frame)
                    return
            self.block(node[2], frame)
        elif kind == "foreach":
            subject = self.value(node[1], frame)
            if not isinstance(subject, PhpArray):
                raise BuildError(f"{self.where(frame, node[5])}: foreach over something that is not an array")
            for key, item in list(subject.items.items()):  # PHP loops over a copy
                if node[2]:
                    self.cell(node[2], frame).v = key
                self.cell(node[3], frame).v = php_copy(item)
                try:
                    self.block(node[4], frame)
                except _PhpContinue:
                    continue
                except _PhpBreak:
                    break
        elif kind == "while":
            rounds = 0
            while php_truthy(self.value(node[1], frame)):
                rounds += 1
                if rounds > 1_000_000:
                    raise BuildError(f"{self.where(frame, node[3])}: this loop does not end")
                try:
                    self.block(node[2], frame)
                except _PhpContinue:
                    continue
                except _PhpBreak:
                    break
        elif kind == "block":
            self.block(node[1], frame)
        elif kind == "return":
            raise _PhpReturn(None if node[1] is None else self.value(node[1], frame))
        elif kind == "continue":
            raise _PhpContinue()
        elif kind == "break":
            raise _PhpBreak()
        elif kind == "exit":
            raise _PhpExit()
        elif kind == "include":
            self.include(node, frame)
        elif kind == "function":
            if id(node) not in self.declared:
                self.declare(node, frame.file)
        else:
            raise AssertionError(kind)

    def include(self, node, frame: PhpFrame) -> None:
        _, word, target, line = node
        where = self.where(frame, line)
        path = self.value(target, frame)
        if not isinstance(path, str):
            raise BuildError(f"{where}: unsupported {word}")
        here = posixpath.dirname(frame.file)
        if path.startswith(self.FS_ROOT + "/"):  # __DIR__ . '/x.php'
            shown = posixpath.normpath(path[len(self.FS_ROOT) + 1:])
            candidates = [shown]
        elif path.startswith("/"):
            raise BuildError(f"{where}: {word} of a fixed server path {path!r}")
        elif path.startswith(("./", "../")):  # relative to the requested page
            shown, candidates = path, [posixpath.normpath(posixpath.join(self.cwd, path))]
        else:  # include_path ('.'), then the including file's folder
            shown, candidates = path, [
                posixpath.normpath(posixpath.join(self.cwd, path)),
                posixpath.normpath(posixpath.join(here, path)),
            ]
        found = next((c for c in candidates if c in self.site.fileset), None)
        if found is None:
            if word.startswith("require"):
                raise BuildError(f"{where}: {word} not found: {shown!r} (tried {candidates})")
            # PHP only warns on a missing include and carries on with the page.
            self.missing.append(f"{frame.file}: {word} '{shown}' does not exist, left out")
            return
        if word.endswith("_once") and found in self.page_included:
            return
        self.included.add(found)
        self.page_included.add(found)
        try:
            self.run_file(found, frame, frame.depth + 1)
        except _PhpReturn:
            pass

    # -- variables ---------------------------------------------------------

    def cell(self, name: str, frame: PhpFrame) -> PhpCell:
        cell = frame.vars.get(name)
        if cell is None:
            cell = frame.vars[name] = PhpCell()
        return cell

    def array_for_write(self, node, frame: PhpFrame, where: str) -> PhpArray:
        """The array an assignment like $a['x'][] = ... writes into."""
        if node[0] == "var":
            cell = self.cell(node[1], frame)
            if cell.v is None:
                cell.v = PhpArray()
            array = cell.v
        elif node[0] == "index":
            parent = self.array_for_write(node[1], frame, where)
            if node[2] is None:
                array = PhpArray()
                parent.push(array)
            else:
                key = php_key(self.value(node[2], frame), where)
                array = parent.items.get(key)
                if array is None:
                    array = PhpArray()
                    parent.set(key, array)
        else:
            raise BuildError(f"{where}: unsupported PHP: a variable is needed here")
        if not isinstance(array, PhpArray):
            raise BuildError(f"{where}: a value that is not an array is used as one")
        return array

    def quiet(self, node, frame: PhpFrame):
        """Read for isset() and ??: something that does not exist is null."""
        if node[0] == "var":
            cell = frame.vars.get(node[1])
            return None if cell is None else cell.v
        if node[0] == "index" and node[2] is not None:
            base = self.quiet(node[1], frame)
            if base is None:
                return None
            where = self.where(frame, node[3])
            if not isinstance(base, PhpArray):
                raise BuildError(f"{where}: unsupported PHP: [] on a value that is not an array")
            return base.items.get(php_key(self.value(node[2], frame), where))
        return self.value(node, frame)

    # -- expressions -------------------------------------------------------

    def value(self, node, frame: PhpFrame):
        kind = node[0]
        if kind == "value":
            return node[1]
        if kind == "var":
            cell = frame.vars.get(node[1])
            if cell is None:
                raise BuildError(f"{self.where(frame, node[2])}: undefined variable {node[1]}")
            return cell.v
        if kind == "index":
            where = self.where(frame, node[3])
            if node[2] is None:
                raise BuildError(f"{where}: [] can only be assigned to")
            base = self.value(node[1], frame)
            if not isinstance(base, PhpArray):
                raise BuildError(f"{where}: unsupported PHP: [] on a value that is not an array")
            key = php_key(self.value(node[2], frame), where)
            if key not in base.items:
                raise BuildError(f"{where}: the array has no entry {key!r}")
            return base.items[key]
        if kind == "call":
            return self.call(node, frame)
        if kind == "assign":
            _, op, target, source, line = node
            where = self.where(frame, line)
            result = php_copy(self.value(source, frame))
            if op == ".=":
                result = php_str(self.value(target, frame), where) + php_str(result, where)
            if target[0] == "var":
                self.cell(target[1], frame).v = result
            else:
                array = self.array_for_write(target[1], frame, where)
                if target[2] is None:
                    array.push(result)
                else:
                    array.set(php_key(self.value(target[2], frame), where), result)
            return result
        if kind == "binary":
            _, op, left, right, line = node
            if op == "&&":
                return php_truthy(self.value(left, frame)) and php_truthy(self.value(right, frame))
            if op == "||":
                return php_truthy(self.value(left, frame)) or php_truthy(self.value(right, frame))
            where = self.where(frame, line)
            a, b = self.value(left, frame), self.value(right, frame)
            if op == ".":
                return php_str(a, where) + php_str(b, where)
            if op == "===":
                return php_identical(a, b, where)
            if op == "!==":
                return not php_identical(a, b, where)
            if op == "|" and type(a) is int and type(b) is int:
                return a | b
            raise BuildError(f"{where}: unsupported use of '{op}'")
        if kind == "not":
            return not php_truthy(self.value(node[1], frame))
        if kind == "string":
            return php_str(self.value(node[1], frame), self.where(frame, node[2]))
        if kind == "coalesce":
            left = self.quiet(node[1], frame)
            return left if left is not None else self.value(node[2], frame)
        if kind == "ternary":
            return self.value(node[2] if php_truthy(self.value(node[1], frame)) else node[3], frame)
        if kind == "isset":
            return all(self.quiet(target, frame) is not None for target in node[1])
        if kind == "array":
            array = PhpArray()
            for key, item in node[1]:
                item = php_copy(self.value(item, frame))
                if key is None:
                    array.push(item)
                else:
                    array.set(php_key(self.value(key, frame), self.where(frame, node[2])), item)
            return array
        if kind == "closure":
            return PhpFunction("{closure}", node[1], node[2], frame.file)
        if kind == "dir":
            folder = posixpath.dirname(frame.file)
            return self.FS_ROOT + ("/" + folder if folder else "")
        raise AssertionError(kind)

    def call(self, node, frame: PhpFrame):
        _, name, args, line = node
        where = self.where(frame, line)
        lower = name.lower()
        function = self.functions.get(lower)
        if function is not None:
            if len(args) != len(function.params):
                raise BuildError(f"{where}: {name}() takes {len(function.params)} values, not {len(args)}")
            scope = {}
            for (param, by_ref), arg in zip(function.params, args):
                if not by_ref:
                    scope[param] = PhpCell(php_copy(self.value(arg, frame)))
                elif arg[0] == "var":
                    scope[param] = self.cell(arg[1], frame)
                else:
                    raise BuildError(f"{where}: only a plain variable can be passed by reference")
            return self.run_function(function, scope, where)
        builtin = getattr(self, "fn_" + lower, None)
        if builtin is None:
            raise BuildError(f"{where}: unsupported PHP function {name}()")
        by_ref = self.BY_REFERENCE.get(lower, ())
        values = [
            self.array_for_write(arg, frame, where) if i in by_ref else self.value(arg, frame)
            for i, arg in enumerate(args)
        ]
        if lower not in self._signatures:
            self._signatures[lower] = inspect.signature(builtin)
        try:
            self._signatures[lower].bind(where, *values)
        except TypeError:
            raise BuildError(f"{where}: unsupported way of calling {name}()") from None
        return builtin(where, *values)

    def call_back(self, function, values, where: str):
        if not isinstance(function, PhpFunction) or len(function.params) != len(values) \
                or any(by_ref for _, by_ref in function.params):
            raise BuildError(f"{where}: unsupported callback")
        scope = {param: PhpCell(php_copy(value)) for (param, _), value in zip(function.params, values)}
        return self.run_function(function, scope, where)

    def run_function(self, function: PhpFunction, scope, where: str):
        self.calls += 1
        if self.calls > 100:
            raise BuildError(f"{where}: functions call each other too deeply")
        try:
            self.block(function.body, PhpFrame(scope, function.file))
        except _PhpReturn as result:
            return result.value
        except (_PhpContinue, _PhpBreak):
            raise BuildError(f"{where}: 'continue' or 'break' outside a loop") from None
        finally:
            self.calls -= 1
        return None

    # -- text helpers ------------------------------------------------------

    def text(self, value, where: str) -> str:
        if not isinstance(value, str):
            raise BuildError(f"{where}: text was expected here")
        return value

    def array(self, value, where: str) -> PhpArray:
        if not isinstance(value, PhpArray):
            raise BuildError(f"{where}: an array was expected here")
        return value

    def utf8(self, value: str, where: str) -> str:
        try:
            return value.encode("latin-1").decode("utf-8")
        except UnicodeDecodeError:
            raise BuildError(f"{where}: text that is not valid UTF-8: {value[:60]!r}") from None

    @staticmethod
    def bytes_of(value: str) -> str:
        return value.encode("utf-8").decode("latin-1")

    def regex(self, pattern, where: str):
        """-> (compiled pattern, whether it has the /u modifier)."""
        m = re.fullmatch(r"/((?:[^/\\]|\\.)*)/(u?)", pattern, re.S) if isinstance(pattern, str) else None
        if not m:
            raise BuildError(f"{where}: unsupported regular expression {pattern!r}")
        unicode = m.group(2) == "u"
        parts = []
        for atom in PCRE_ATOM.finditer(m.group(1)):
            piece = atom.group()
            if atom.group("other") is not None or (unicode and piece.startswith("\\x") and int(piece[2:], 16) > 0x7F):
                raise BuildError(f"{where}: unsupported regular expression {pattern!r}")
            if piece == "\\s":
                parts.append(PCRE_SPACE_UNICODE if unicode else PCRE_SPACE)
            elif atom.group("literal"):
                parts.append(re.escape(piece))
            else:
                parts.append(piece)
        try:
            return re.compile("".join(parts)), unicode
        except re.error:
            raise BuildError(f"{where}: unsupported regular expression {pattern!r}") from None

    def data_path(self, path, where: str):
        """A file of the site that PHP code reads, or None if it does not exist."""
        path = self.text(path, where)
        if not path.startswith(self.FS_ROOT + "/"):
            raise BuildError(f"{where}: only files named through __DIR__ can be read, not {path!r}")
        rel = posixpath.normpath(path[len(self.FS_ROOT) + 1:])
        if rel.startswith(".."):
            raise BuildError(f"{where}: the file is outside the site: {rel!r}")
        if rel in self.site.fileset:
            return rel
        self.missing.append(f"{self.page}: data file '{rel}' does not exist, the page carries on without it")
        return None

    # -- PHP's own functions (only what the site calls) -----------------------

    def fn_htmlspecialchars(self, where, value, flags, encoding):
        if flags not in (ENT_QUOTES, ENT_QUOTES | ENT_SUBSTITUTE) or str(encoding).upper() != "UTF-8":
            raise BuildError(f"{where}: htmlspecialchars() is only supported with ENT_QUOTES and 'UTF-8'")
        value = self.text(value, where)
        self.utf8(value, where)
        return php_htmlspecialchars(value)

    def fn_trim(self, where, value):
        return self.text(value, where).strip(" \t\n\r\0\x0b")

    def fn_strtolower(self, where, value):
        return self.text(value, where).translate(ASCII_LOWER)

    def fn_mb_strtolower(self, where, value, encoding="UTF-8"):
        if str(encoding).upper() != "UTF-8":
            raise BuildError(f"{where}: mb_strtolower() is only supported for UTF-8")
        return self.bytes_of(self.utf8(self.text(value, where), where).lower())

    def fn_function_exists(self, where, name):
        name = self.text(name, where).lower()
        if name in self.functions or hasattr(self, "fn_" + name):
            return True
        raise BuildError(f"{where}: cannot tell whether the server has {name}()")

    def fn_strpos(self, where, haystack, needle):
        found = self.text(haystack, where).find(self.text(needle, where))
        return False if found < 0 else found

    def fn_explode(self, where, separator, value, limit=None):
        separator, value = self.text(separator, where), self.text(value, where)
        if separator == "" or (limit is not None and (type(limit) is not int or limit < 1)):
            raise BuildError(f"{where}: unsupported way of calling explode()")
        return PhpArray(value.split(separator) if limit is None else value.split(separator, limit - 1))

    def fn_implode(self, where, separator, values):
        return self.text(separator, where).join(php_str(v, where) for v in self.array(values, where).values())

    def fn_preg_replace(self, where, pattern, replacement, subject):
        regex, unicode = self.regex(pattern, where)
        replacement, subject = self.text(replacement, where), self.text(subject, where)
        if "\\" in replacement or "$" in replacement:
            raise BuildError(f"{where}: unsupported preg_replace() replacement {replacement!r}")
        if not unicode:
            return regex.sub(lambda m: replacement, subject)
        replacement = self.utf8(replacement, where)
        return self.bytes_of(regex.sub(lambda m: replacement, self.utf8(subject, where)))

    def fn_preg_split(self, where, pattern, subject):
        regex, unicode = self.regex(pattern, where)
        if regex.match(""):
            raise BuildError(f"{where}: unsupported preg_split() pattern {pattern!r}")
        subject = self.text(subject, where)
        if not unicode:
            return PhpArray(regex.split(subject))
        return PhpArray(self.bytes_of(part) for part in regex.split(self.utf8(subject, where)))

    def fn_strnatcasecmp(self, where, a, b):
        return php_strnatcmp(self.text(a, where), self.text(b, where), True)

    def fn_count(self, where, values):
        return len(self.array(values, where).items)

    def fn_in_array(self, where, needle, values, strict):
        if strict is not True:
            raise BuildError(f"{where}: in_array() is only supported in strict mode")
        return any(php_identical(needle, item, where) for item in self.array(values, where).values())

    def fn_array_values(self, where, values):
        return PhpArray(php_copy(v) for v in self.array(values, where).values())

    def fn_array_unique(self, where, values):
        seen, result = set(), PhpArray()
        for key, item in self.array(values, where).items.items():
            text = php_str(item, where)
            if text not in seen:
                seen.add(text)
                result.set(key, item)
        return result

    def fn_array_flip(self, where, values):
        result = PhpArray()
        for key, item in self.array(values, where).items.items():
            if isinstance(item, bool) or not isinstance(item, (int, str)):
                raise BuildError(f"{where}: array_flip() needs text or whole numbers")
            result.set(php_key(item, where), key)
        return result

    def fn_array_map(self, where, function, values):
        result = PhpArray()
        for key, item in self.array(values, where).items.items():
            result.set(key, php_copy(self.call_back(function, [item], where)))
        return result

    def fn_usort(self, where, values, function):
        def compare(a, b):
            order = self.call_back(function, [a, b], where)
            if type(order) is not int:
                raise BuildError(f"{where}: the usort() callback must return a whole number")
            return order

        ordered = sorted(values.values(), key=functools.cmp_to_key(compare))  # stable, like PHP 8
        values.items = dict(enumerate(ordered))
        values.next_index = len(ordered)
        return True

    def fn_natcasesort(self, where, values):
        def compare(a, b):
            return php_strnatcmp(php_str(a[1], where), php_str(b[1], where), True)

        values.items = dict(sorted(values.items.items(), key=functools.cmp_to_key(compare)))
        return True

    def fn_end(self, where, values):
        return php_copy(values.values()[-1]) if values.items else False

    def fn_array_pop(self, where, values):
        if not values.items:
            return None
        _, item = values.items.popitem()
        values.next_index = max((k + 1 for k in values.items if isinstance(k, int)), default=0)
        return item

    def fn_is_readable(self, where, path):
        return self.data_path(path, where) is not None

    def fn_fopen(self, where, path, mode):
        if mode not in ("r", "rb"):
            raise BuildError(f"{where}: files can only be opened for reading")
        rel = self.data_path(path, where)
        if rel is None:
            return False
        self.data_files.add(rel)
        return PhpFileHandle(re.findall(r"[^\n]*\n|[^\n]+", self.site.text(rel)))

    def fn_fclose(self, where, handle):
        return True

    def fn_fgetcsv(self, where, handle, length=None, separator=",", enclosure='"', escape=None):
        if not isinstance(handle, PhpFileHandle) or length not in (None, 0) \
                or (separator, enclosure, escape) != (",", '"', ""):
            raise BuildError(f"{where}: fgetcsv() is only supported as fgetcsv($handle, 0, ',', '\"', '')")
        if handle.pos >= len(handle.lines):
            return False
        handle.pos += 1
        return PhpArray(php_csv_fields(handle.lines[handle.pos - 1], where))

    def fn_error_log(self, where, message):
        message = php_str(message, where).replace(self.FS_ROOT + "/", "")
        self.missing.append(f"{self.page}: the page reported a problem: {message}")
        return True

    def fn_header(self, where, line, replace=True, code=None):
        name, _, target = self.text(line, where).partition(":")
        if name.strip().lower() != "location" or not target.strip():
            raise BuildError(f"{where}: unsupported header() {line!r}")
        self.redirects[self.page] = target.strip()
        return None


def redirect_page(url: str) -> str:
    """Static stand-in for a PHP page that only sends 'Location: ...'."""
    link = escape(url, quote=True)
    script = json.dumps(url).replace("<", "\\u003c")
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        "  <title>Redirecting</title>\n"
        f"  <script>location.replace({script});</script>\n"
        f'  <meta http-equiv="refresh" content="0; url={link}">\n'
        "</head>\n"
        "<body>\n"
        f'  <p>This page has moved: <a href="{link}">{link}</a></p>\n'
        "</body>\n"
        "</html>\n"
    )


# --------------------------------------------------------------------------
# Link rewriting
# --------------------------------------------------------------------------

ATTR_URL = re.compile(
    r"""(?P<pre>(?<!\w)(?<!\w-)(?:href|src|action|poster|background)\s*=\s*)"""
    r"""(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<uq>[^\s"'<>`]+))""",
    re.I,
)
CSS_URL = re.compile(
    r"""(?P<pre>url\(\s*)(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<uq>[^\s"'()]+))""",
    re.I,
)
ORIGIN_IN_TEXT = re.compile(
    r"""(?P<q>["'])(?P<url>https?://(?:www\.)?ieee-ai-for-science\.org/[^"'\s]*)(?P=q)""", re.I
)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
BASE_TAG = re.compile(r"""<base\b[^>]*?\bhref\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)


def find_base(text: str):
    """The page's <base href="..."> (the first one that is not commented out)."""
    comments = [(m.start(), m.end()) for m in HTML_COMMENT.finditer(text)]
    for m in BASE_TAG.finditer(text):
        if not any(a <= m.start() < b for a, b in comments):
            return m
    return None


class Site:
    def __init__(self, source, files: list[str]):
        self.source = source
        self.files = files
        self.fileset = set(files)
        self.dirs = {""}
        for f in files:
            d = posixpath.dirname(f)
            while d:
                self.dirs.add(d)
                d = posixpath.dirname(d)
        self._text: dict[str, str] = {}
        self.rename: dict[str, str] = {}
        self.rewrites: Counter = Counter()

    def text(self, rel: str) -> str:
        # latin-1 round-trips every byte, so untouched text stays byte-identical
        # whatever encoding the page was saved in.
        if rel not in self._text:
            self._text[rel] = self.source.read(rel).decode("latin-1")
        return self._text[rel]

    # -- URL -> path inside the congress site ------------------------------

    def locate(self, raw: str, src_page: str):
        """Return (path, is_dir, explicit, query+fragment) for a link that points
        inside the congress site, or None for every other link."""
        url = unescape(raw).strip()
        if not url or url.lower().startswith(NON_LINK_SCHEMES):
            return None
        # Browsers read "https:///host/x" (a typo in some pages) as "https://host/x".
        url = re.sub(r"^(https?:)/{3,}", r"\1//", url, flags=re.I)
        try:
            parts = urlsplit(urljoin(ORIGIN_BASE + ORIGIN_ROOT + quote(src_page), url))
            explicit = bool(urlsplit(url).netloc) or url.startswith("/")
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or parts.hostname not in ORIGIN_HOSTS:
            return None
        path = unquote(parts.path, encoding="latin-1")
        if path == "/" and explicit:
            # The old domain root is only a hosting placeholder; "/" means home.
            path = ORIGIN_ROOT
        if path + "/" == ORIGIN_ROOT:
            path = ORIGIN_ROOT
        if not path.startswith(ORIGIN_ROOT):
            return None
        rel = path[len(ORIGIN_ROOT):]
        is_dir = rel == "" or rel.endswith("/")
        rel = posixpath.normpath(rel) if rel else ""
        rel = "" if rel == "." else rel
        if rel.startswith(".."):
            return None
        if rel in self.dirs:
            is_dir = True
        tail = ("?" + parts.query if parts.query else "") + ("#" + parts.fragment if parts.fragment else "")
        return rel, is_dir, explicit, tail

    def relative(self, target: str, is_dir: bool, out_page: str) -> str:
        start = posixpath.dirname(out_page) or "."
        rel = posixpath.relpath(target or ".", start)
        if is_dir:
            rel = "./" if rel == "." else rel + "/"
        return quote(rel.encode("latin-1"), safe="/-._~!$()*+,;=:@")

    def map_url(self, raw: str, src_page: str, out_page: str):
        found = self.locate(raw, src_page)
        if not found:
            return None
        rel, is_dir, explicit, tail = found
        target = rel if is_dir else self.rename.get(rel, rel)
        if not explicit and target == rel:
            return None  # an ordinary relative link that still works as written
        self.rewrites["absolute -> relative" if explicit else ".php -> .html"] += 1
        return self.relative(target, is_dir, out_page) + tail

    def _sub(self, pattern, text: str, src_page: str, out_page: str) -> str:
        def repl(m):
            for group, wrap in (("dq", '"'), ("sq", "'"), ("uq", "")):
                raw = m.group(group)
                if raw is not None:
                    break
            new = self.map_url(raw, src_page, out_page)
            if new is None:
                return m.group(0)
            return m.group("pre") + wrap + escape(new, quote=True) + wrap

        return pattern.sub(repl, text)

    def link_page(self, text: str, page: str) -> str:
        """The address the page's relative links start from: the page itself or,
        with <base href>, a name inside the folder that tag points to."""
        base = find_base(text)
        if base is None:
            return page
        raw = base.group("dq") if base.group("dq") is not None else base.group("sq")
        found = self.locate(raw, page)
        if not found:
            raise BuildError(f"{page}: <base href={raw!r}> points outside the congress site")
        folder = found[0] if found[1] else posixpath.dirname(found[0])
        return posixpath.join(folder, "-")

    def rewrite_html(self, text: str, src_page: str, out_page: str) -> str:
        base = find_base(text)
        if base is None:
            text = self._sub(ATTR_URL, text, src_page, out_page)
            return self._sub(CSS_URL, text, src_page, out_page)
        # <base href> stays, as a relative link to the same folder, and every
        # other link of the page keeps starting from that folder.
        inner = self.link_page(text, src_page)
        head, tag, tail = text[:base.start()], text[base.start():base.end()], text[base.end():]
        if any(not hidden and self.locate(raw, src_page) for raw, hidden, _ in iter_links(head)):
            raise BuildError(f"{src_page}: links in front of <base href> are not supported")
        tag = self._sub(ATTR_URL, tag, src_page, out_page)
        for pattern in (ATTR_URL, CSS_URL):
            tail = self._sub(pattern, tail, inner, inner)
        return head + tag + tail

    def rewrite_css(self, text: str, rel: str) -> str:
        return self._sub(CSS_URL, text, rel, rel)

    def rewrite_strings(self, text: str, document: str) -> str:
        def repl(m):
            new = self.map_url(m.group("url"), document, self.rename.get(document, document))
            return m.group(0) if new is None else m.group("q") + new + m.group("q")

        return ORIGIN_IN_TEXT.sub(repl, text)


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------


SF_DATALESS = 0x40000000  # macOS: the content exists only in iCloud, not on disk


def is_current(dest: Path, data: bytes) -> bool:
    try:
        info = dest.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size != len(data):
        return False
    if getattr(info, "st_flags", 0) & SF_DATALESS:
        return False  # replacing it is quicker than downloading it to compare
    return dest.read_bytes() == data


def iter_links(text: str):
    comments = [(m.start(), m.end()) for m in HTML_COMMENT.finditer(text)]
    for pattern in (ATTR_URL, CSS_URL):
        for m in pattern.finditer(text):
            raw = m.group("dq") if m.group("dq") is not None else m.group("sq")
            if raw is None:
                raw = m.group("uq")
            hidden = any(a <= m.start() < b for a, b in comments)
            yield raw, hidden, m.start()


def build(source_path: Path, out: Path, raw_dir: Path | None = None) -> int:
    source = open_source(source_path)

    # Two names that differ only in upper/lower case cannot both be checked out
    # on macOS or Windows; keep the one the pages actually refer to.
    kept, skipped = [], []
    for rel in source.files:
        (skipped if is_skipped(rel) else kept).append(rel)
    by_lower = defaultdict(list)
    for rel in kept:
        by_lower[rel.lower()].append(rel)
    clashes = {k: v for k, v in by_lower.items() if len(v) > 1}

    site = Site(source, kept)
    php_files = [f for f in kept if f.endswith(".php")]
    renderer = PhpRenderer(site)
    rendered, failed = {}, {}
    for rel in php_files:
        try:
            rendered[rel] = renderer.render_page(rel)
        except BuildError as error:
            # Not fatal for a fragment that only works inside the pages that
            # include it; decided below, once the fragments are known.
            rendered[rel], failed[rel] = "", error
        if rel in renderer.redirects:
            rendered[rel] = redirect_page(renderer.redirects[rel])

    def linked_targets():
        targets = set()
        pages = {**rendered, **{f: site.text(f) for f in kept if f.endswith(HTML_SUFFIXES)}}
        for page, text in pages.items():
            start = site.link_page(text, page)
            for raw, _hidden, _pos in iter_links(text):
                found = site.locate(raw, start)
                if found:
                    targets.add(found[0])
        return targets

    linked = linked_targets()
    dropped_clash = []
    for names in clashes.values():
        used = [n for n in names if n in linked]
        if len(used) > 1:
            raise BuildError(f"files differ only by case and are both linked: {names}")
        keep = used[0] if used else names[-1]
        for n in names:
            if n != keep:
                dropped_clash.append((n, keep))
                site.fileset.discard(n)
    kept = [f for f in kept if f in site.fileset]

    # Files that are only ever pulled in by include (top bar, footer ...) are
    # fragments, not pages.
    partials = {f for f in renderer.included if f not in linked}
    pages = [f for f in php_files if f not in partials]
    for page in pages:
        if page in failed:
            raise failed[page]

    for page in pages:
        new = page[: -len(".php")] + ".html"
        if new in site.fileset:
            site.rename[new] = new[: -len(".html")] + STATIC_TWIN_SUFFIX
        site.rename[page] = new
    out_names = Counter(site.rename.get(f, f).lower() for f in kept if f not in partials)
    dupes = [n for n, c in out_names.items() if c > 1]
    if dupes:
        raise BuildError(f"output names collide: {dupes}")

    outputs: dict[str, bytes] = {}
    unmapped_origin = []
    for rel in kept:
        if rel in partials:
            continue
        out_rel = site.rename.get(rel, rel)
        if rel in renderer.redirects:
            target = renderer.redirects[rel]
            data = redirect_page(site.map_url(target, rel, out_rel) or target).encode("latin-1")
        elif rel in rendered:
            data = site.rewrite_html(rendered[rel], rel, out_rel).encode("latin-1")
        elif rel.endswith(HTML_SUFFIXES):
            data = site.rewrite_html(site.text(rel), rel, out_rel).encode("latin-1")
        elif rel.endswith(".css"):
            data = site.rewrite_css(site.text(rel), rel).encode("latin-1")
        elif rel.endswith(TEXT_SUFFIXES):
            text = site.text(rel)
            if rel in DOCUMENT_OF:
                text = site.rewrite_strings(text, DOCUMENT_OF[rel])
            elif any(site.locate(m.group("url"), rel) for m in ORIGIN_IN_TEXT.finditer(text)):
                unmapped_origin.append(rel)
            data = text.encode("latin-1")
        else:
            data = source.read(rel)
        outputs[out_rel] = data

    if unmapped_origin:
        raise BuildError(
            "these files still point at the old address; add them to DOCUMENT_OF "
            f"with the page that loads them: {unmapped_origin}"
        )

    # -- check every link that stays inside the congress site ---------------
    out_dirs = {""}
    for f in outputs:
        d = posixpath.dirname(f)
        while d:
            out_dirs.add(d)
            d = posixpath.dirname(d)
    dead = defaultdict(lambda: {"visible": set(), "hidden": set()})
    leftovers = Counter()
    for out_rel, data in outputs.items():
        if not out_rel.endswith(HTML_SUFFIXES):
            continue
        text = data.decode("latin-1")
        folder = posixpath.dirname(out_rel)
        base = find_base(text)
        if base:  # by now a relative link to a folder of this site
            href = unescape(base.group("dq") if base.group("dq") is not None else base.group("sq"))
            if urlsplit(href).scheme or href.startswith("/"):
                raise BuildError(f"{out_rel}: <base href={href!r}> was not rewritten")
            folder = posixpath.normpath(posixpath.join(folder, unquote(href, encoding="latin-1")))
            if not href.endswith("/"):
                folder = posixpath.dirname(folder)
            folder = "" if folder == "." else folder
        for raw, hidden, pos in iter_links(text):
            if base and base.start() <= pos < base.end():
                continue
            url = unescape(raw).strip()
            if not url or url.lower().startswith(NON_LINK_SCHEMES):
                continue
            try:
                parts = urlsplit(url)
            except ValueError:
                continue
            if parts.scheme or parts.netloc:
                if parts.hostname in ORIGIN_HOSTS and parts.path.startswith(ORIGIN_ROOT):
                    leftovers[url] += 1
                continue
            if url.startswith("/"):
                continue  # root of the old domain: was already outside this site
            path = unquote(parts.path, encoding="latin-1")
            if not path:
                continue
            target = posixpath.normpath(posixpath.join(folder, path))
            target = "" if target == "." else target
            if target.startswith(".."):
                ok = False
            elif target in out_dirs:
                ok = (posixpath.join(target, "index.html") if target else "index.html") in outputs
            else:
                ok = target in outputs
            if not ok:
                dead[target]["hidden" if hidden else "visible"].add(out_rel)
    if leftovers:
        raise BuildError(f"links to the old address were not rewritten: {dict(leftovers)}")

    # -- write --------------------------------------------------------------
    # Touch only what changed. Deleting the whole folder and writing it again
    # makes sync tools (this repository lives in iCloud Drive) bring the old
    # copies back as "name 2.jpg" duplicates.
    written = removed = 0
    for out_rel, data in outputs.items():
        dest = out / out_rel
        if is_current(dest, data):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink() or dest.exists():
            dest.unlink()
        dest.write_bytes(data)
        dest.chmod(0o644)
        written += 1
    for path in sorted(out.rglob("*"), reverse=True):  # children before parents
        rel = path.relative_to(out).as_posix()
        if path.is_dir() and not path.is_symlink():
            if rel not in out_dirs and not any(path.iterdir()):
                path.rmdir()
        elif rel not in outputs:
            path.unlink()
            removed += 1
    if raw_dir:
        for rel in pages:
            dest = raw_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(rendered[rel].encode("latin-1"))

    # -- report -------------------------------------------------------------
    size = sum(len(d) for d in outputs.values())
    print(f"{len(outputs)} files ({size / 1e6:.1f} MB) in {out}")
    print(f"  written: {written}, already up to date: {len(outputs) - written}, stale files removed: {removed}")
    print(f"  PHP pages rendered to HTML: {len(pages)}")
    print(f"  PHP fragments merged into pages (not published on their own): {len(partials)}")
    for kind, count in sorted(site.rewrites.items()):
        print(f"  links rewritten, {kind}: {count}")
    twins = {k: v for k, v in site.rename.items() if not k.endswith(".php")}
    if twins:
        print("  static pages renamed because a PHP page has the same name:")
        for old, new in sorted(twins.items()):
            print(f"    {old} -> {new}")
    if dropped_clash:
        print("  dropped (same name as another file except for upper/lower case):")
        for dropped, keep in dropped_clash:
            print(f"    {dropped} (kept {keep})")
    if renderer.redirects:
        print("  PHP pages that only redirect (published as a redirect page):")
        for page, target in sorted(renderer.redirects.items()):
            print(f"    {page} -> {target}")
    if renderer.data_files:
        print("  data files read by PHP pages (their content is now part of those pages):")
        for rel in sorted(renderer.data_files):
            print(f"    {rel}")
    for note in sorted(set(renderer.missing)):
        print(f"  warning: {note}")
    if skipped:
        print(f"  developer files left out: {len(skipped)}")
        for rel in skipped:
            print(f"    {rel}")
    visible = {t: v["visible"] for t, v in dead.items() if v["visible"]}
    hidden_only = [t for t, v in dead.items() if not v["visible"]]
    print(f"  links to files that are not in the source: {len(visible)} visible, "
          f"{len(hidden_only)} only inside HTML comments")
    for target, users in sorted(visible.items()):
        sample = ", ".join(sorted(users)[:3]) + (" ..." if len(users) > 3 else "")
        print(f"    {target}  <- {sample}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", type=Path, help="the site archive (.tar.gz or .zip) or its extracted folder")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"output folder (default: {DEFAULT_OUT})")
    parser.add_argument("--raw-dir", type=Path, help="also write the rendered pages before link rewriting (for checking)")
    args = parser.parse_args()
    try:
        return build(args.source.expanduser(), args.out.expanduser(), args.raw_dir)
    except BuildError as error:
        print(f"build failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
