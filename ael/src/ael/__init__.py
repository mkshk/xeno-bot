"""AEL: Agent Execution Language.

This release contains the front end only: lexer, parser, typed AST and
diagnostics. Type checking, IR, runtime and capabilities are planned; see
docs/ROADMAP.md.
"""
from .diagnostics import Diagnostic, Diagnostics, Severity, Span, render
from .parser import parse, parse_type

__version__ = "0.0.1"
__all__ = ["parse", "parse_type", "Diagnostic", "Diagnostics", "Severity", "Span", "render", "__version__"]
