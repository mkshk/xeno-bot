"""AEL parser: tokens -> typed AST (recursive descent, Pratt-style expressions).

Errors inside a block are recorded and the parser resynchronises at the next
statement keyword or closing brace, so one run reports several problems
instead of stopping at the first one (important for the LLM repair loop).
"""
from __future__ import annotations

from typing import Callable

from . import ast as A
from .diagnostics import CompileError, Diagnostic, Diagnostics, Span
from .lexer import StringPart, T, Token, tokenize

STMT_KEYWORDS = {"step", "let", "if", "for", "parallel", "verify", "agent"}
STEP_RESERVED = {"use", "retry", "timeout", "verify", "after", "on_failure", "description"}
COMPARISON = {"==", "!=", "<", ">", "<=", ">="}
PRECEDENCE = {"or": 1, "and": 2, "==": 4, "!=": 4, "<": 4, ">": 4, "<=": 4, ">=": 4, "in": 4,
              "+": 5, "-": 5, "*": 6, "/": 6, "%": 6}


class _Sync(Exception):
    """Internal: abort the current item and resynchronise."""


class Parser:
    def __init__(self, tokens: list[Token], diags: Diagnostics | None = None, base: tuple[int, int] | None = None):
        self.toks = tokens
        self.i = 0
        self.diags = diags if diags is not None else Diagnostics()
        self.base = base  # (line, col) offset for expressions parsed out of strings

    # ------------------------------------------------------------ token helpers
    @property
    def tok(self) -> Token:
        return self.toks[self.i]

    def peek(self, offset: int = 1) -> Token:
        return self.toks[min(self.i + offset, len(self.toks) - 1)]

    def advance(self) -> Token:
        tok = self.toks[self.i]
        if tok.kind is not T.EOF:
            self.i += 1
        return tok

    def span(self, tok: Token) -> Span:
        return tok.span.shifted(*self.base) if self.base else tok.span

    def check(self, kind: T, text: str | None = None) -> bool:
        return self.tok.kind is kind and (text is None or self.tok.text == text)

    def accept(self, kind: T, text: str | None = None) -> Token | None:
        if self.check(kind, text):
            return self.advance()
        return None

    def check_kw(self, word: str) -> bool:
        return self.tok.is_kw(word)

    def accept_kw(self, word: str) -> Token | None:
        return self.advance() if self.tok.is_kw(word) else None

    def fail(self, code: str, message: str, tok: Token | None = None, hint: str | None = None) -> _Sync:
        tok = tok or self.tok
        self.diags.error(code, message, self.span(tok), hint)
        return _Sync()

    def describe(self, tok: Token) -> str:
        if tok.kind is T.EOF:
            return "end of file"
        if tok.kind in (T.IDENT, T.KEYWORD):
            return f"{tok.kind.value} '{tok.text}'"
        if tok.kind in (T.STRING, T.NUMBER, T.DURATION):
            return f"{tok.kind.value} {tok.text}"
        return f"'{tok.text}'"

    def expect(self, kind: T, what: str | None = None, hint: str | None = None) -> Token:
        if self.tok.kind is kind:
            return self.advance()
        raise self.fail("E0101", f"expected {what or repr(kind.value)}, found {self.describe(self.tok)}", hint=hint)

    def expect_ident(self, what: str = "a name") -> Token:
        if self.tok.kind is T.IDENT:
            return self.advance()
        if self.tok.kind is T.KEYWORD:
            raise self.fail("E0102", f"'{self.tok.text}' is a reserved word and cannot be used as {what}",
                            hint="pick another name, e.g. add a suffix")
        raise self.fail("E0101", f"expected {what}, found {self.describe(self.tok)}")

    def skip_separators(self) -> None:
        while self.tok.kind in (T.COMMA, T.SEMI):
            self.advance()

    def sync(self, stop: Callable[[Token], bool] | None = None) -> None:
        """Skip to the next statement start or the closing brace of the current block."""
        depth = 0
        while self.tok.kind is not T.EOF:
            tok = self.tok
            if depth == 0 and tok.kind is T.RBRACE:
                return
            if depth == 0 and tok.kind is T.KEYWORD and tok.text in STMT_KEYWORDS | {"workflow", "schema"}:
                return
            if depth == 0 and stop and stop(tok):
                return
            if tok.kind is T.LBRACE:
                depth += 1
            elif tok.kind is T.RBRACE:
                depth -= 1
            self.advance()

    def block(self, item: Callable[[], None], what: str) -> Span:
        """Parse `{ item* }`, recovering from errors inside items."""
        open_tok = self.expect(T.LBRACE, f"'{{' to open {what}")
        while True:
            self.skip_separators()
            if self.check(T.RBRACE):
                close = self.advance()
                return self.span(open_tok).to(self.span(close))
            if self.check(T.EOF):
                raise self.fail("E0103", f"missing '}}' to close {what}", open_tok,
                                hint=f"{what} opened here is never closed")
            start = self.i
            try:
                item()
            except _Sync:
                if self.i == start:
                    self.advance()
                self.sync()

    # ------------------------------------------------------------ module
    def parse_module(self) -> A.Module:
        mod = A.Module()
        while not self.check(T.EOF):
            start = self.i
            try:
                if self.check_kw("workflow"):
                    mod.workflows.append(self.workflow())
                elif self.check_kw("schema"):
                    mod.schemas.append(self.schema())
                elif self.check_kw("agent"):
                    mod.agents.append(self.agent())
                else:
                    raise self.fail("E0104", f"expected 'workflow', 'schema' or 'agent' at top level, found {self.describe(self.tok)}",
                                    hint="steps and statements go inside a workflow { ... } block")
            except _Sync:
                if self.i == start:
                    self.advance()
                self.sync()
                if self.check(T.RBRACE):
                    self.advance()
        return mod

    # ------------------------------------------------------------ types
    def type_expr(self) -> A.TypeExpr:
        tok = self.tok
        if tok.kind is T.KEYWORD and tok.text == "null":
            self.advance()
            name = "Null"
        else:
            name = self.expect_ident("a type name").text
        args: list[A.TypeExpr] = []
        if self.check(T.OP, "<"):
            self.advance()
            args.append(self.type_expr())
            while self.accept(T.COMMA):
                args.append(self.type_expr())
            self.expect_type_close()
        optional = bool(self.accept(T.QUESTION))
        return A.TypeExpr(name, args, optional, self.span(tok))

    def expect_type_close(self) -> None:
        if self.check(T.OP, ">"):
            self.advance()
            return
        raise self.fail("E0101", f"expected '>' to close type arguments, found {self.describe(self.tok)}")

    # ------------------------------------------------------------ schema
    def schema(self) -> A.SchemaDecl:
        kw = self.advance()
        name = self.expect_ident("a schema name").text
        fields: list[A.FieldDecl] = []

        def item() -> None:
            ftok = self.expect_ident("a field name")
            self.expect(T.COLON, "':' after field name", hint="fields are written `name: Type`")
            ftype = self.type_expr()
            default = self.expression() if self.accept(T.EQ) else None
            # an optional description, shown to models that fill the schema: `total: Float "amount due"`
            description = self.string_value("a field description") if self.check(T.STRING) else None
            fields.append(A.FieldDecl(ftok.text, ftype, default, description, span=self.span(ftok)))

        span = self.block(item, f"schema '{name}'")
        return A.SchemaDecl(name, fields, self.span(kw).to(span))

    # ------------------------------------------------------------ workflow
    def workflow(self) -> A.WorkflowDecl:
        kw = self.advance()
        name = self.expect_ident("a workflow name").text
        wf = A.WorkflowDecl(name)

        def item() -> None:
            tok = self.tok
            if tok.kind is T.IDENT and self.peek().kind in (T.COLON, T.LBRACE):
                key = tok.text
                if key == "description":
                    self.advance(), self.expect(T.COLON, "':'")
                    wf.description = self.string_value("description")
                    return
                if key == "input":
                    self.advance()
                    wf.inputs.extend(self.input_block("input"))
                    return
                if key == "output":
                    self.advance()
                    wf.outputs.extend(self.output_block())
                    return
                if key == "config":
                    self.advance()
                    wf.config.extend(self.property_block("config"))
                    return
                if key == "permissions":
                    self.advance()
                    wf.permissions = self.permissions()
                    return
            if tok.is_kw("agent"):
                wf.agents.append(self.agent())
                return
            stmt = self.statement()
            wf.body.append(stmt)

        span = self.block(item, f"workflow '{name}'")
        wf.span = self.span(kw).to(span)
        return wf

    def input_block(self, what: str) -> list[A.InputDecl]:
        decls: list[A.InputDecl] = []

        def item() -> None:
            ntok = self.expect_ident(f"an {what} name")
            self.expect(T.COLON, f"':' after {what} name", hint=f"{what}s are written `name: Type` or `name: Type = default`")
            itype = self.type_expr()
            default = self.expression() if self.accept(T.EQ) else None
            decls.append(A.InputDecl(ntok.text, itype, default, self.span(ntok)))

        self.block(item, f"{what} block")
        return decls

    def output_block(self) -> list[A.OutputDecl]:
        decls: list[A.OutputDecl] = []

        def item() -> None:
            ntok = self.expect_ident("an output name")
            otype = None
            if self.accept(T.COLON):
                otype = self.type_expr()
            self.expect(T.EQ, "'=' and the value of the output",
                        hint="outputs are written `name = expression` or `name: Type = expression`")
            decls.append(A.OutputDecl(ntok.text, otype, self.expression(), self.span(ntok)))

        self.block(item, "output block")
        return decls

    def property_block(self, what: str) -> list[A.Property]:
        props: list[A.Property] = []

        def item() -> None:
            props.append(self.property())

        self.block(item, f"{what} block")
        return props

    def property(self) -> A.Property:
        ktok = self.tok
        if ktok.kind is T.STRING:
            self.advance()
            key = self.plain_string(ktok)
        elif ktok.kind in (T.IDENT, T.KEYWORD):
            key = self.advance().text
            # dotted keys, e.g. `filesystem.read: [...]` in permissions
            while self.check(T.DOT) and self.peek().kind in (T.IDENT, T.KEYWORD):
                self.advance()
                key += "." + self.advance().text
        else:
            raise self.fail("E0101", f"expected a property name, found {self.describe(ktok)}")
        self.expect(T.COLON, f"':' after '{key}'", hint="properties are written `name: value`")
        return A.Property(key, self.expression(), self.span(ktok))

    def permissions(self) -> A.PermissionDecl:
        start = self.tok
        if self.accept(T.COLON):
            preset = self.expect_ident("a permission preset (e.g. read_only)")
            return A.PermissionDecl(preset=preset.text, span=self.span(start))
        return A.PermissionDecl(entries=self.property_block("permissions"), span=self.span(start))

    # ------------------------------------------------------------ agent
    def agent(self) -> A.AgentDecl:
        kw = self.advance()
        name = self.expect_ident("an agent name").text
        ag = A.AgentDecl(name)

        def item() -> None:
            ktok = self.tok
            if not (ktok.kind is T.IDENT or ktok.is_kw("workflow")):
                raise self.fail("E0101", f"expected an agent property, found {self.describe(ktok)}")
            key = ktok.text
            if key == "input" and self.peek().kind is T.LBRACE:
                self.advance()
                ag.inputs.extend(self.input_block("input"))
                return
            if key == "budget" and self.peek().kind is T.LBRACE:
                self.advance()
                for p in self.property_block("budget"):
                    ag.budget[p.key] = self.int_value(p.value, f"budget.{p.key}")
                return
            if key == "permissions":
                self.advance()
                ag.permissions = self.permissions()
                return
            self.advance()
            self.expect(T.COLON, f"':' after '{key}'")
            if key == "model":
                ag.model = self.dotted_value("model")
            elif key in ("objective", "context", "instructions"):
                setattr(ag, key, self.expression())
            elif key == "tools":
                ag.tools = self.capref_list()
            elif key == "workflow":
                ag.workflow = self.expect_ident("a workflow name").text
            elif key == "output":
                ag.output = self.type_expr()
            elif key == "max_iterations":
                ag.max_iterations = self.int_value(self.expression(), key)
            elif key == "timeout":
                ag.timeout_ms = self.duration_value(key)
            elif key == "memory":
                ag.memory = self.expect_ident("none, read or read_write").text
            else:
                raise self.fail("E0105", f"unknown agent property '{key}'", ktok,
                                hint="agents accept model, objective, context, instructions, tools, permissions, "
                                     "workflow, input, output, max_iterations, timeout, budget, memory")

        span = self.block(item, f"agent '{name}'")
        ag.span = self.span(kw).to(span)
        return ag

    def capref_list(self) -> list[A.CapRef]:
        self.expect(T.LBRACKET, "'[' to start a list of capabilities")
        refs: list[A.CapRef] = []
        while not self.check(T.RBRACKET):
            refs.append(self.capref())
            if not self.accept(T.COMMA):
                break
        self.expect(T.RBRACKET, "']' to close the list")
        return refs

    def capref(self) -> A.CapRef:
        first = self.tok
        if first.kind not in (T.IDENT, T.KEYWORD):
            raise self.fail("E0106", f"expected a capability name such as filesystem.read, found {self.describe(first)}")
        path = [self.advance().text]
        while self.accept(T.DOT):
            seg = self.tok
            if seg.kind not in (T.IDENT, T.KEYWORD):
                raise self.fail("E0106", f"expected a name after '.', found {self.describe(seg)}")
            path.append(self.advance().text)
        version = None
        last = self.toks[self.i - 1]
        if self.accept(T.AT):
            vtok = self.tok
            if vtok.kind in (T.NUMBER, T.IDENT):
                version = self.advance().text
            else:
                raise self.fail("E0106", f"expected a version after '@', found {self.describe(vtok)}", hint="e.g. filesystem.scan@1")
            last = vtok
        return A.CapRef(path, version, self.span(first).to(self.span(last)))

    # ------------------------------------------------------------ statements
    def statement(self) -> A.Stmt:
        tok = self.tok
        if tok.is_kw("step"):
            return self.step()
        if tok.is_kw("let"):
            return self.let()
        if tok.is_kw("if"):
            return self.if_stmt()
        if tok.is_kw("for"):
            return self.for_each()
        if tok.is_kw("parallel"):
            return self.parallel()
        if tok.is_kw("verify"):
            return self.verify_stmt()
        if tok.kind is T.IDENT and self.peek().kind is T.COLON:
            raise self.fail("E0107", f"'{tok.text}: ...' is not valid here",
                            hint="arguments belong inside a step { ... }; workflow properties are "
                                 "description, input, output, config and permissions")
        raise self.fail("E0108", f"expected a statement (step, let, if, for each, parallel, verify), found {self.describe(tok)}")

    def stmt_block(self, what: str) -> tuple[list[A.Stmt], Span]:
        stmts: list[A.Stmt] = []

        def item() -> None:
            stmts.append(self.statement())

        span = self.block(item, what)
        return stmts, span

    def step(self) -> A.StepStmt:
        kw = self.advance()
        name = self.expect_ident("a step name").text
        st = A.StepStmt(name, None)
        seen: set[str] = set()

        def item() -> None:
            tok = self.tok
            if tok.is_kw("use"):
                self.advance()
                if st.capability is not None:
                    raise self.fail("E0109", f"step '{name}' has more than one 'use'", tok,
                                    hint="split the work into two steps")
                st.capability = self.capref()
                return
            if tok.is_kw("verify"):
                self.advance()
                st.verify.extend(self.verify_clauses(f"verify block of step '{name}'"))
                return
            if tok.kind not in (T.IDENT, T.KEYWORD):
                raise self.fail("E0101", f"expected 'use', an argument or a step option, found {self.describe(tok)}")
            key = tok.text
            if tok.kind is T.KEYWORD and self.peek().kind is not T.COLON:
                # a step body holds no statements, so `schema: X` is an argument; anything else is a mistake
                raise self.fail("E0127", f"'{key}' is not allowed inside a step",
                                hint="a step contains `use`, arguments, options and `verify`; "
                                     "put control flow around steps, not inside them")
            if key in seen and key not in STEP_RESERVED:
                self.diags.error("E0110", f"argument '{key}' is given twice in step '{name}'", self.span(tok))
            seen.add(key)
            if key == "retry" and self.peek().kind is T.LBRACE:
                self.advance()
                st.retry = self.retry_block()
                return
            self.advance()
            self.expect(T.COLON, f"':' after '{key}'", hint="arguments are written `name: value`")
            if key == "retry":
                st.retry = A.RetryDecl(attempts=self.int_value(self.expression(), "retry"), span=self.span(tok))
            elif key == "timeout":
                st.timeout_ms = self.duration_value("timeout")
            elif key == "after":
                st.after = self.name_list("after")
            elif key == "on_failure":
                mode = self.expect_ident("fail or continue")
                if mode.text not in ("fail", "continue"):
                    raise self.fail("E0111", f"on_failure must be 'fail' or 'continue', not '{mode.text}'", mode)
                st.on_failure = mode.text
            elif key == "description":
                st.description = self.string_value("description")
            else:
                st.args.append(A.Property(key, self.expression(), self.span(tok)))

        span = self.block(item, f"step '{name}'")
        st.span = self.span(kw).to(span)
        if st.capability is None:
            self.diags.error("E0112", f"step '{name}' does not say what to run", self.span(kw),
                             hint="add `use <capability>`, e.g. `use filesystem.read`")
        return st

    def retry_block(self) -> A.RetryDecl:
        start = self.tok
        r = A.RetryDecl(span=self.span(start))
        for p in self.property_block("retry"):
            if p.key == "attempts":
                r.attempts = self.int_value(p.value, "retry.attempts")
            elif p.key == "backoff":
                if not (isinstance(p.value, A.Name) and p.value.id in ("fixed", "exponential")):
                    self.diags.error("E0113", "retry.backoff must be fixed or exponential", p.span)
                else:
                    r.backoff = p.value.id
            elif p.key in ("delay", "max_delay"):
                if isinstance(p.value, A.DurationLit):
                    setattr(r, "delay_ms" if p.key == "delay" else "max_delay_ms", p.value.ms)
                else:
                    self.diags.error("E0113", f"retry.{p.key} must be a duration such as 2s", p.span)
            elif p.key == "on":
                vals = p.value.items if isinstance(p.value, A.ListExpr) else [p.value]
                kinds = []
                for v in vals:
                    if isinstance(v, A.Name) and v.id in ("error", "timeout", "verification"):
                        kinds.append(v.id)
                    else:
                        self.diags.error("E0113", "retry.on accepts error, timeout and verification", p.span)
                r.on = kinds
            else:
                self.diags.error("E0113", f"unknown retry option '{p.key}'", p.span,
                                 hint="retry accepts attempts, backoff, delay, max_delay and on")
        return r

    def name_list(self, what: str) -> list[A.Name]:
        self.expect(T.LBRACKET, f"'[' to start the {what} list")
        names: list[A.Name] = []
        while not self.check(T.RBRACKET):
            ntok = self.expect_ident("a step name")
            names.append(A.Name(ntok.text, self.span(ntok)))
            if not self.accept(T.COMMA):
                break
        self.expect(T.RBRACKET, "']'")
        return names

    def let(self) -> A.LetStmt:
        kw = self.advance()
        ntok = self.expect_ident("a variable name")
        ltype = self.type_expr() if self.accept(T.COLON) else None
        self.expect(T.EQ, "'=' in let", hint="write `let name = expression`")
        value = self.expression()
        return A.LetStmt(ntok.text, ltype, value, self.span(kw))

    def if_stmt(self) -> A.IfStmt:
        kw = self.advance()
        cond = self.expression()
        then, _ = self.stmt_block("if block")
        otherwise: list[A.Stmt] = []
        if self.accept_kw("else"):
            if self.check_kw("if"):
                otherwise = [self.if_stmt()]
            else:
                otherwise, _ = self.stmt_block("else block")
        return A.IfStmt(cond, then, otherwise, self.span(kw))

    def for_each(self) -> A.ForEachStmt:
        kw = self.advance()
        if not self.accept_kw("each"):
            raise self.fail("E0114", "expected 'each' after 'for'", hint="loops are written `for each item in items { ... }`")
        var = self.expect_ident("a loop variable").text
        if not self.accept_kw("in"):
            raise self.fail("E0114", f"expected 'in' after 'for each {var}'")
        iterable = self.expression()
        loop = A.ForEachStmt(var, iterable, [], span=self.span(kw))
        while not self.check(T.LBRACE):
            opt = self.tok
            if opt.kind is T.IDENT and opt.text == "limit":
                self.advance()
                loop.limit = self.int_value(self.expression(), "limit")
            elif opt.is_kw("parallel"):
                self.advance()
                loop.parallel = self.int_value(self.expression(), "parallel") if self.check(T.NUMBER) else 4
            else:
                raise self.fail("E0114", f"expected 'limit N', 'parallel N' or '{{', found {self.describe(opt)}")
        loop.body, _ = self.stmt_block("for each block")
        return loop

    def parallel(self) -> A.ParallelStmt:
        kw = self.advance()
        body, _ = self.stmt_block("parallel block")
        return A.ParallelStmt(body, self.span(kw))

    def verify_stmt(self) -> A.VerifyStmt:
        kw = self.advance()
        name = self.expect_ident("a name for the verification").text
        clauses = self.verify_clauses(f"verify '{name}'")
        return A.VerifyStmt(name, clauses, self.span(kw))

    def verify_clauses(self, what: str) -> list[A.VerifyClause]:
        clauses: list[A.VerifyClause] = []

        def item() -> None:
            tok = self.tok
            if tok.is_kw("expect"):
                self.advance()
                expr = self.expression()
                message = None
                if self.accept(T.COMMA):
                    mtok = self.tok
                    if mtok.kind is not T.STRING:
                        raise self.fail("E0117", f"the expect message must be a string, found {self.describe(mtok)}")
                    self.advance()
                    message = self.string_expr(mtok)
                clauses.append(A.ExpectClause(expr, message, self.span(tok)))
            elif tok.is_kw("check"):
                self.advance()
                cap = self.capref()
                args = self.property_block("check arguments") if self.check(T.LBRACE) else []
                expect = self.expression() if self.accept_kw("expect") else None
                clauses.append(A.CheckClause(cap, args, expect, self.span(tok)))
            else:
                raise self.fail("E0115", f"expected 'expect' or 'check' in {what}, found {self.describe(tok)}",
                                hint="e.g. `expect len(files) > 0` or `check filesystem.exists { path: out.path }`")

        self.block(item, what)
        return clauses

    # ------------------------------------------------------------ value helpers
    def plain_string(self, tok: Token) -> str:
        parts: list[StringPart] = tok.value  # type: ignore[assignment]
        if any(p.is_expr for p in parts):
            raise self.fail("E0116", "interpolation ${...} is not allowed here", tok)
        return "".join(p.text for p in parts)

    def string_value(self, what: str) -> str:
        tok = self.tok
        if tok.kind is not T.STRING:
            raise self.fail("E0117", f"{what} must be a string, found {self.describe(tok)}")
        self.advance()
        return self.plain_string(tok)

    def dotted_value(self, what: str) -> str:
        if self.check(T.STRING):
            return self.string_value(what)
        ref = self.capref()
        return str(ref)

    def int_value(self, expr: A.Expr, what: str) -> int:
        if isinstance(expr, A.Literal) and isinstance(expr.value, int) and not isinstance(expr.value, bool):
            return expr.value
        self.diags.error("E0118", f"{what} must be a whole number", getattr(expr, "span", self.span(self.tok)))
        return 1

    def duration_value(self, what: str) -> int:
        tok = self.tok
        if tok.kind is T.DURATION:
            self.advance()
            return int(tok.value)  # type: ignore[arg-type]
        raise self.fail("E0119", f"{what} must be a duration such as 30s or 5m, found {self.describe(tok)}")

    # ------------------------------------------------------------ expressions
    def expression(self, min_prec: int = 0) -> A.Expr:
        left = self.unary()
        while True:
            tok = self.tok
            op = tok.text if (tok.kind is T.OP or tok.kind is T.KEYWORD and tok.text in ("and", "or", "in")) else None
            if op is None or op not in PRECEDENCE or PRECEDENCE[op] <= min_prec:
                return left
            self.advance()
            right = self.expression(PRECEDENCE[op])
            if op in COMPARISON | {"in"} and isinstance(left, A.Binary) and left.op in COMPARISON | {"in"}:
                self.diags.error("E0120", "comparisons cannot be chained", self.span(tok),
                                 hint="combine them with `and`: a < b and b < c")
            left = A.Binary(op, left, right, _span(left).to(_span(right)))

    def unary(self) -> A.Expr:
        tok = self.tok
        if tok.is_kw("not"):
            self.advance()
            operand = self.expression(3)  # binds looser than comparison: not a == b -> not (a == b)
            return A.Unary("not", operand, self.span(tok).to(_span(operand)))
        if tok.kind is T.OP and tok.text == "-":
            self.advance()
            operand = self.unary()
            return A.Unary("-", operand, self.span(tok).to(_span(operand)))
        return self.postfix(self.primary())

    def postfix(self, expr: A.Expr) -> A.Expr:
        while True:
            if self.check(T.DOT):
                self.advance()
                ntok = self.tok
                if ntok.kind not in (T.IDENT, T.KEYWORD):
                    raise self.fail("E0121", f"expected a field name after '.', found {self.describe(ntok)}")
                self.advance()
                expr = A.Attr(expr, ntok.text, _span(expr).to(self.span(ntok)))
            elif self.check(T.LBRACKET):
                self.advance()
                index = self.expression()
                close = self.expect(T.RBRACKET, "']' after index")
                expr = A.Index(expr, index, _span(expr).to(self.span(close)))
            else:
                return expr

    def primary(self) -> A.Expr:
        tok = self.tok
        sp = self.span(tok)
        if tok.kind is T.NUMBER:
            self.advance()
            return A.Literal(tok.value, sp)
        if tok.kind is T.DURATION:
            self.advance()
            return A.DurationLit(int(tok.value), tok.text, sp)  # type: ignore[arg-type]
        if tok.kind is T.STRING:
            self.advance()
            return self.string_expr(tok)
        if tok.kind is T.KEYWORD:
            if tok.text in ("true", "false"):
                self.advance()
                return A.Literal(tok.text == "true", sp)
            if tok.text == "null":
                self.advance()
                return A.Literal(None, sp)
            if tok.text in ("agent", "workflow"):  # agent.x / workflow.x references in expressions
                self.advance()
                return A.Name(tok.text, sp)
            hints = {
                "for": "there are no comprehensions: field access on a list projects (`docs.content` is the list "
                       "of every doc's content); to call a capability per item, use a `for each` loop of steps",
                "if": "there are no conditional expressions: use default(x, fallback), or an `if` block of steps",
            }
            raise self.fail("E0122", f"'{tok.text}' cannot start an expression", hint=hints.get(tok.text))
        if tok.kind is T.IDENT:
            self.advance()
            if self.check(T.LPAREN):
                return self.call(tok)
            return A.Name(tok.text, sp)
        if tok.kind is T.LPAREN:
            self.advance()
            inner = self.expression()
            self.expect(T.RPAREN, "')'")
            return inner
        if tok.kind is T.LBRACKET:
            return self.list_expr()
        if tok.kind is T.LBRACE:
            return self.map_expr()
        raise self.fail("E0123", f"expected a value, found {self.describe(tok)}")

    def call(self, name_tok: Token) -> A.Call:
        self.advance()  # (
        args: list[A.Expr] = []
        while not self.check(T.RPAREN):
            args.append(self.expression())
            if not self.accept(T.COMMA):
                break
        close = self.expect(T.RPAREN, f"')' to close the call to {name_tok.text}")
        return A.Call(name_tok.text, args, self.span(name_tok).to(self.span(close)))

    def list_expr(self) -> A.ListExpr:
        open_tok = self.advance()
        items: list[A.Expr] = []
        while not self.check(T.RBRACKET):
            if self.check(T.EOF):
                raise self.fail("E0103", "missing ']' to close the list", open_tok)
            items.append(self.expression())
            if not self.accept(T.COMMA):
                break
        close = self.expect(T.RBRACKET, "',' or ']' in list")
        return A.ListExpr(items, self.span(open_tok).to(self.span(close)))

    def map_expr(self) -> A.MapExpr:
        open_tok = self.advance()
        items: list[tuple[str, A.Expr]] = []
        while not self.check(T.RBRACE):
            if self.check(T.EOF):
                raise self.fail("E0103", "missing '}' to close the map", open_tok)
            ktok = self.tok
            if ktok.kind is T.STRING:
                self.advance()
                key = self.plain_string(ktok)
            elif ktok.kind in (T.IDENT, T.KEYWORD):
                key = self.advance().text
            else:
                raise self.fail("E0124", f"expected a map key, found {self.describe(ktok)}")
            self.expect(T.COLON, f"':' after map key '{key}'")
            items.append((key, self.expression()))
            if not self.accept(T.COMMA):
                break
        close = self.expect(T.RBRACE, "',' or '}' in map")
        return A.MapExpr(items, self.span(open_tok).to(self.span(close)))

    def string_expr(self, tok: Token) -> A.Expr:
        parts: list[StringPart] = tok.value  # type: ignore[assignment]
        if all(not p.is_expr for p in parts):
            return A.Literal("".join(p.text for p in parts), self.span(tok))
        out: list[str | A.Expr] = []
        for part in parts:
            if not part.is_expr:
                if part.text:
                    out.append(part.text)
                continue
            base = (part.line, part.col)
            if self.base:  # nested inside an already-shifted string
                base = (self.base[0] + part.line - 1, part.col if part.line > 1 else self.base[1] + part.col - 1)
            try:
                sub_tokens = tokenize(part.text)
            except CompileError as exc:
                d = exc.diagnostic
                self.diags.error(d.code, d.message, d.span.shifted(*base), d.hint)
                continue
            sub = Parser(sub_tokens, self.diags, base)
            try:
                expr = sub.expression()
                if not sub.check(T.EOF):
                    sub.fail("E0125", f"unexpected {sub.describe(sub.tok)} in ${{...}}")
                out.append(expr)
            except _Sync:
                continue
        return A.Interp(out, self.span(tok))


def _span(node: A.Expr) -> Span:
    return node.span


def parse(source: str) -> tuple[A.Module, Diagnostics]:
    """Parse source into a Module. Syntax errors are returned as diagnostics, never raised."""
    diags = Diagnostics()
    try:
        tokens = tokenize(source)
    except CompileError as exc:
        diags.items.append(exc.diagnostic)
        return A.Module(), diags
    parser = Parser(tokens, diags)
    module = parser.parse_module()
    return module, diags


def parse_type(text: str) -> A.TypeExpr:
    """Parse a type written in AEL syntax, e.g. "List<File>" (used by capability signatures)."""
    diags = Diagnostics()
    parser = Parser(tokenize(text), diags)
    try:
        t = parser.type_expr()
        if not parser.check(T.EOF):
            raise parser.fail("E0126", f"unexpected {parser.describe(parser.tok)} after type")
    except _Sync:
        pass
    if not diags.ok:
        raise CompileError(diags.errors[0])
    return t


def parses_as_expression(text: str) -> bool:
    """Whether `text` is exactly one AEL expression (used to tell expressions from plain text)."""
    diags = Diagnostics()
    try:
        parser = Parser(tokenize(text), diags)
        parser.expression()
        return diags.ok and parser.check(T.EOF)
    except (_Sync, CompileError, Exception):
        return False


__all__ = ["parse", "parse_type", "parses_as_expression", "Parser", "Diagnostic"]
