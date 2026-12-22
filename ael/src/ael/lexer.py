"""AEL lexer: source text -> tokens.

Whitespace and newlines are insignificant (blocks use braces). Comments are
`//`, `#` (to end of line) and `/* ... */`. Strings are double-quoted with
escapes and `${expr}` interpolation, or triple-quoted (\"\"\"...\"\"\") for
multi-line text such as prompts. Durations are a number glued to a unit:
`250ms 30s 5m 2h 1d`.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .diagnostics import CompileError, Diagnostic, Span


class T(str, Enum):
    IDENT = "identifier"
    KEYWORD = "keyword"
    STRING = "string"
    NUMBER = "number"
    DURATION = "duration"
    LBRACE = "{"
    RBRACE = "}"
    LPAREN = "("
    RPAREN = ")"
    LBRACKET = "["
    RBRACKET = "]"
    COMMA = ","
    COLON = ":"
    DOT = "."
    EQ = "="
    ARROW = "->"
    QUESTION = "?"
    AT = "@"
    SEMI = ";"
    OP = "operator"
    EOF = "end of file"


# Reserved words. Block property names such as `input`, `output`, `retry`,
# `timeout` and `description` are *contextual*: they stay ordinary identifiers
# so `input.directory` and an argument named `timeout` keep working.
KEYWORDS = frozenset({
    "workflow", "step", "agent", "schema", "let", "if", "else", "for", "each", "in",
    "parallel", "verify", "expect", "check", "use", "true", "false", "null", "and", "or", "not",
})

DURATION_UNITS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}

TWO_CHAR_OPS = {"==", "!=", "<=", ">="}
ONE_CHAR_OPS = set("<>+-*/%")


@dataclass
class StringPart:
    """A piece of a string literal: plain text, or `${...}` source to parse as an expression."""

    text: str
    is_expr: bool = False
    line: int = 0
    col: int = 0


@dataclass
class Token:
    kind: T
    text: str
    span: Span
    value: object = None  # number value, duration ms, or list[StringPart] for strings

    def is_kw(self, word: str) -> bool:
        return self.kind is T.KEYWORD and self.text == word

    def __repr__(self) -> str:
        return f"Token({self.kind.name}, {self.text!r}, {self.span})"


class Lexer:
    def __init__(self, source: str):
        self.src = source
        self.pos = 0
        self.line = 1
        self.col = 1

    # -- helpers ---------------------------------------------------------
    def _peek(self, offset: int = 0) -> str:
        i = self.pos + offset
        return self.src[i] if i < len(self.src) else ""

    def _advance(self) -> str:
        ch = self.src[self.pos]
        self.pos += 1
        if ch == "\n":
            self.line += 1
            self.col = 1
        else:
            self.col += 1
        return ch

    def _error(self, code: str, message: str, line: int, col: int, hint: str | None = None) -> CompileError:
        return CompileError(Diagnostic(code, message, Span.point(line, col), hint=hint))

    # -- main ------------------------------------------------------------
    def tokens(self) -> list[Token]:
        out: list[Token] = []
        while True:
            self._skip_trivia()
            if self.pos >= len(self.src):
                out.append(Token(T.EOF, "", Span.point(self.line, self.col)))
                return out
            out.append(self._next())

    def _skip_trivia(self) -> None:
        while self.pos < len(self.src):
            ch = self._peek()
            if ch in " \t\r\n":
                self._advance()
            elif ch == "#" or (ch == "/" and self._peek(1) == "/"):
                while self.pos < len(self.src) and self._peek() != "\n":
                    self._advance()
            elif ch == "/" and self._peek(1) == "*":
                line, col = self.line, self.col
                self._advance(), self._advance()
                while not (self._peek() == "*" and self._peek(1) == "/"):
                    if self.pos >= len(self.src):
                        raise self._error("E0003", "unterminated block comment", line, col)
                    self._advance()
                self._advance(), self._advance()
            else:
                return

    def _next(self) -> Token:
        line, col = self.line, self.col
        ch = self._peek()
        if ch.isalpha() or ch == "_":
            return self._ident(line, col)
        if ch.isdigit():
            return self._number(line, col)
        if ch == '"':
            if self.src.startswith('"""', self.pos):
                return self._triple_string(line, col)
            return self._string(line, col)
        two = self.src[self.pos:self.pos + 2]
        if two == "->":
            self._advance(), self._advance()
            return Token(T.ARROW, "->", Span(line, col, line, col + 2))
        if two in TWO_CHAR_OPS:
            self._advance(), self._advance()
            return Token(T.OP, two, Span(line, col, line, col + 2))
        simple = {
            "{": T.LBRACE, "}": T.RBRACE, "(": T.LPAREN, ")": T.RPAREN, "[": T.LBRACKET,
            "]": T.RBRACKET, ",": T.COMMA, ":": T.COLON, ".": T.DOT, "=": T.EQ, "?": T.QUESTION,
            "@": T.AT, ";": T.SEMI,
        }
        if ch in simple:
            self._advance()
            return Token(simple[ch], ch, Span(line, col, line, col + 1))
        if ch in ONE_CHAR_OPS:
            self._advance()
            return Token(T.OP, ch, Span(line, col, line, col + 1))
        if ch == "!":
            raise self._error("E0001", "unexpected character '!'", line, col, hint="use `not` for negation, `!=` for inequality")
        if ch in ("&", "|"):
            raise self._error("E0001", f"unexpected character {ch!r}", line, col, hint="use `and` / `or`")
        if ch == "'":
            raise self._error("E0001", "unexpected character \"'\"", line, col, hint='strings use double quotes: "text"')
        raise self._error("E0001", f"unexpected character {ch!r}", line, col)

    def _ident(self, line: int, col: int) -> Token:
        start = self.pos
        while self._peek().isalnum() or self._peek() == "_":
            self._advance()
        text = self.src[start:self.pos]
        kind = T.KEYWORD if text in KEYWORDS else T.IDENT
        return Token(kind, text, Span(line, col, line, self.col))

    def _number(self, line: int, col: int) -> Token:
        start = self.pos
        while self._peek().isdigit() or self._peek() == "_":
            self._advance()
        is_float = False
        if self._peek() == "." and self._peek(1).isdigit():
            is_float = True
            self._advance()
            while self._peek().isdigit() or self._peek() == "_":
                self._advance()
        num_text = self.src[start:self.pos].replace("_", "")
        value: float | int = float(num_text) if is_float else int(num_text)
        # A unit glued to the number makes a duration: 30s, 1.5h, 250ms.
        unit_start = self.pos
        while self._peek().isalpha():
            self._advance()
        unit = self.src[unit_start:self.pos]
        if unit:
            if unit not in DURATION_UNITS:
                raise self._error(
                    "E0004", f"unknown duration unit {unit!r}", line, col,
                    hint="durations use ms, s, m, h or d, e.g. 30s",
                )
            ms = int(round(value * DURATION_UNITS[unit]))
            return Token(T.DURATION, self.src[start:self.pos], Span(line, col, line, self.col), ms)
        return Token(T.NUMBER, self.src[start:self.pos], Span(line, col, line, self.col), value)

    def _escape(self, line: int, col: int) -> str:
        self._advance()  # backslash
        ch = self._peek()
        mapping = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "$": "$", "0": "\0"}
        if ch in mapping:
            self._advance()
            return mapping[ch]
        if ch == "u":
            self._advance()
            digits = self.src[self.pos:self.pos + 4]
            if len(digits) == 4 and all(c in "0123456789abcdefABCDEF" for c in digits):
                for _ in range(4):
                    self._advance()
                return chr(int(digits, 16))
        raise self._error("E0005", f"invalid escape sequence '\\{ch}'", self.line, self.col - 1)

    def _interp(self, parts: list[StringPart], buf: list[str]) -> None:
        """Consume `${ ... }` (balanced braces, nested strings) into an expression part."""
        if buf:
            parts.append(StringPart("".join(buf)))
            buf.clear()
        start_line, start_col = self.line, self.col
        self._advance(), self._advance()  # ${
        expr_line, expr_col = self.line, self.col
        depth = 1
        expr: list[str] = []
        while True:
            ch = self._peek()
            if ch == "":
                raise self._error("E0006", "unterminated ${...} in string", start_line, start_col)
            if ch == '"':  # nested string inside the expression
                expr.append(self._advance())
                while self._peek() not in ('"', ""):
                    if self._peek() == "\\":
                        expr.append(self._advance())
                    expr.append(self._advance())
                if self._peek() == '"':
                    expr.append(self._advance())
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    self._advance()
                    break
            expr.append(self._advance())
        text = "".join(expr).strip()
        if not text:
            raise self._error("E0006", "empty ${} in string", start_line, start_col)
        parts.append(StringPart("".join(expr), True, expr_line, expr_col))

    def _string(self, line: int, col: int) -> Token:
        self._advance()  # opening quote
        parts: list[StringPart] = []
        buf: list[str] = []
        while True:
            ch = self._peek()
            if ch == "" or ch == "\n":
                raise self._error("E0002", "unterminated string", line, col,
                                  hint='close it with " or use """triple quotes""" for multi-line text')
            if ch == '"':
                self._advance()
                break
            if ch == "\\":
                buf.append(self._escape(line, col))
            elif ch == "$" and self._peek(1) == "{":
                self._interp(parts, buf)
            else:
                buf.append(self._advance())
        if buf or not parts:
            parts.append(StringPart("".join(buf)))
        return Token(T.STRING, self.src[self._start_of(line, col):self.pos], Span(line, col, self.line, self.col), parts)

    def _triple_string(self, line: int, col: int) -> Token:
        for _ in range(3):
            self._advance()
        parts: list[StringPart] = []
        buf: list[str] = []
        while not self.src.startswith('"""', self.pos):
            if self.pos >= len(self.src):
                raise self._error("E0002", "unterminated triple-quoted string", line, col)
            ch = self._peek()
            if ch == "\\":
                buf.append(self._escape(line, col))
            elif ch == "$" and self._peek(1) == "{":
                self._interp(parts, buf)
            else:
                buf.append(self._advance())
        for _ in range(3):
            self._advance()
        if buf or not parts:
            parts.append(StringPart("".join(buf)))
        return Token(T.STRING, '"""...', Span(line, col, self.line, self.col), _dedent(parts))

    def _start_of(self, line: int, col: int) -> int:
        # Offset of (line, col): only used for the token's display text.
        offset = 0
        for _ in range(line - 1):
            offset = self.src.index("\n", offset) + 1
        return offset + col - 1


def _dedent(parts: list[StringPart]) -> list[StringPart]:
    """Docstring-style cleanup of a triple-quoted string: drop one leading newline,
    the common indentation and trailing whitespace. `${...}` parts count as text."""
    import textwrap

    marks = [f"\x00{i}\x00" for i in range(len(parts))]
    joined = "".join(marks[i] if p.is_expr else p.text for i, p in enumerate(parts))
    if joined.startswith("\n"):
        joined = joined[1:]
    joined = textwrap.dedent(joined).rstrip()
    out: list[StringPart] = []
    for i, piece in enumerate(joined.split("\x00")):
        if i % 2 == 0:
            if piece:
                out.append(StringPart(piece))
        else:
            out.append(parts[int(piece)])
    return out or [StringPart("")]


def tokenize(source: str) -> list[Token]:
    return Lexer(source).tokens()
