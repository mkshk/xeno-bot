"""Source positions and compiler diagnostics.

Every stage of the compiler reports problems as Diagnostic objects carrying a
source span, a stable error code and an optional hint. Diagnostics are data:
the CLI renders them for humans, the planner feeds them back to the LLM.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


@dataclass(frozen=True)
class Span:
    """A half-open region of a source file. Lines and columns are 1-based."""

    line: int
    col: int
    end_line: int
    end_col: int

    @staticmethod
    def point(line: int, col: int) -> "Span":
        return Span(line, col, line, col + 1)

    def to(self, other: "Span") -> "Span":
        return Span(self.line, self.col, other.end_line, other.end_col)

    def shifted(self, line: int, col: int) -> "Span":
        """This span re-based onto (line, col): used for expressions inside strings."""
        if self.line == 1:
            return Span(line, col + self.col - 1, line + self.end_line - 1,
                        (col + self.end_col - 1) if self.end_line == 1 else self.end_col)
        return Span(line + self.line - 1, self.col, line + self.end_line - 1, self.end_col)

    def __str__(self) -> str:
        return f"{self.line}:{self.col}"


NO_SPAN = Span(0, 0, 0, 0)


class Severity(str, Enum):
    ERROR = "error"
    WARNING = "warning"


@dataclass
class Diagnostic:
    code: str
    message: str
    span: Span = NO_SPAN
    severity: Severity = Severity.ERROR
    hint: str | None = None

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "message": self.message,
            "line": self.span.line,
            "col": self.span.col,
            "hint": self.hint,
        }


@dataclass
class Diagnostics:
    items: list[Diagnostic] = field(default_factory=list)

    def error(self, code: str, message: str, span: Span = NO_SPAN, hint: str | None = None) -> None:
        self.items.append(Diagnostic(code, message, span, Severity.ERROR, hint))

    def warning(self, code: str, message: str, span: Span = NO_SPAN, hint: str | None = None) -> None:
        self.items.append(Diagnostic(code, message, span, Severity.WARNING, hint))

    def extend(self, other: "Diagnostics") -> None:
        self.items.extend(other.items)

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.items if d.severity is Severity.ERROR]

    @property
    def warnings(self) -> list[Diagnostic]:
        return [d for d in self.items if d.severity is Severity.WARNING]

    @property
    def ok(self) -> bool:
        return not self.errors

    def sorted(self) -> list[Diagnostic]:
        return sorted(self.items, key=lambda d: (d.span.line, d.span.col, d.severity != Severity.ERROR))


class CompileError(Exception):
    """Raised by the lexer/parser to abort on an unrecoverable syntax error."""

    def __init__(self, diagnostic: Diagnostic):
        super().__init__(diagnostic.message)
        self.diagnostic = diagnostic


def render(diags: list[Diagnostic], source: str | None = None, filename: str = "<source>") -> str:
    """Human-readable diagnostics with a source excerpt and caret, like rustc/clang."""
    lines = source.splitlines() if source is not None else []
    out: list[str] = []
    for d in diags:
        out.append(f"{filename}:{d.span.line}:{d.span.col}: {d.severity.value}[{d.code}]: {d.message}")
        if lines and 1 <= d.span.line <= len(lines):
            text = lines[d.span.line - 1]
            gutter = f"{d.span.line:>4} | "
            out.append(gutter + text)
            width = max(1, (d.span.end_col - d.span.col) if d.span.end_line == d.span.line else len(text) - d.span.col + 1)
            out.append(" " * (len(gutter) + d.span.col - 1) + "^" + "~" * (width - 1))
        if d.hint:
            out.append(f"     = hint: {d.hint}")
    return "\n".join(out)
