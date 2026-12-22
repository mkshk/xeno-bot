"""AEL: Agent Execution Language.

Implemented: lexer, parser, typed AST, diagnostics, type system, capability
manifests and registry, semantic checker. The IR, runtime and real capability
implementations are planned; see docs/ROADMAP.md.
"""
from .diagnostics import Diagnostic, Diagnostics, Severity, Span, render
from .parser import parse, parse_type
from .checker import CheckResult, check, check_source
from .capabilities import Registry

__version__ = "0.0.2"
__all__ = ["parse", "parse_type", "check", "check_source", "CheckResult", "Registry", "Diagnostic", "Diagnostics", "Severity", "Span", "render", "__version__"]
