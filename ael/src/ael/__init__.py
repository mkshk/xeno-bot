"""AEL: Agent Execution Language.

Implemented: lexer, parser, typed AST, diagnostics, type system, capability
manifests and registry, semantic checker, IR lowering, plan views and the
runtime. Real filesystem/document capabilities and permission enforcement at
run time are planned; see docs/ROADMAP.md.
"""
from .diagnostics import Diagnostic, Diagnostics, Severity, Span, render
from .parser import parse, parse_type
from .checker import CheckResult, check, check_source
from .capabilities import Registry

__version__ = "0.6.0"
__all__ = ["parse", "parse_type", "check", "check_source", "CheckResult", "Registry", "Diagnostic", "Diagnostics", "Severity", "Span", "render", "__version__"]
