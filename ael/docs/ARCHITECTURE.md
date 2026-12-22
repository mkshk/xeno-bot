# AEL architecture

> Status: the front end, the type system, the capability registry, the checker,
> lowering to IR and the runtime core are implemented. Every other component below is the **design** for later PRs (see
> ROADMAP.md) and does not exist yet.

```
 .ael source ──► lexer ──► parser ──► AST ──► checker ──► lowering ──► IR (JSON, versioned)
   ▲                         │                  │  ▲                       │
   │                    diagnostics ◄───────────┘  │                       ▼
 planner (LLM) ◄── repair loop ◄── diagnostics     │                 runtime scheduler
                                                   │                       │
                                       capability manifest ──► registry ◄──┤
                                                                 │         ▼
                                                     policy (ael.toml)   store (SQLite/Postgres)
```

## Stages

| Stage | Module | Input → output | Status |
|---|---|---|---|
| Lexing | `ael.lexer` | text → tokens | implemented |
| Parsing | `ael.parser` | tokens → `ael.ast.Module` + diagnostics | implemented |
| Checking | `ael.checker` | AST + registry → `CheckResult` (types, resolved contracts, regions) + diagnostics | implemented |
| Lowering | `ael.ir` | `CheckResult` → IR document (`ael-ir/1` JSON), validated | implemented |
| Views | `ael.plan` | IR → execution plan text, Mermaid flowchart | implemented |
| Running | `ael.runtime` | IR + inputs + bindings + policy → run record | implemented |
| Persisting | `ael.store` | run events ↔ SQLite / Postgres | PR 6 |
| Planning | `ael.planner` | natural language → source (repaired until it checks) | PR 8 |

Each stage only consumes the output of the stage before it. The runtime never sees
source, and the planner never sees the runtime: it gets the capability manifest
and compiler diagnostics, nothing else.

## Diagnostics

Every problem is a `Diagnostic(code, message, span, severity, hint)`. Codes are
stable and grouped by stage:

| Range | Stage |
|---|---|
| E00xx | lexer |
| E01xx | parser |
| E02xx | names and types |
| E03xx | capabilities and permissions (static); run-time checks raise `PermissionDenied` |
| W02xx | checker warnings |
| E04xx | IR / lowering (PR 3) |

The parser recovers at statement boundaries, so one run lists several errors. This
matters for the repair loop: the planner fixes all of them in one round instead of
one per round. `ael check --json` gives the same data in machine-readable form.

## IR

The IR is a tree of graphs, and regions (`if`, `for each`, `parallel`) are nodes
that contain graphs. Every dependency points to an earlier node of the same
graph, so each graph is acyclic and can be scheduled on its own.

Effect ordering is decided at compile time:

- Read-only nodes follow data.
- Nodes that touch the same resource family, where one of them writes, keep
  their source order.
- `parallel { }` turns that ordering off.

The document pins the exact capability contracts and argument defaults, so it
can be audited and replayed without the source or the manifests. The full
format is in [IR.md](IR.md).

## Runtime (PR 4; persistence in PR 6)

The implemented behaviour is specified in [RUNTIME_SPEC.md](RUNTIME_SPEC.md). The design still to come:

- **Node states:** PENDING, READY, RUNNING, SUCCEEDED, FAILED, SKIPPED, CANCELLED, WAITING_FOR_APPROVAL.
- **Scheduling:** a node becomes READY when all its edges are satisfied. Read-only nodes run concurrently, up to a worker limit. A resource semaphore (`gpu=1`) serialises model calls.
- **Retries:** governed by the step's `retry` block. Permission and validation errors are never retried.
- **Checkpoints:** a checkpoint is written after every node. On resume, SUCCEEDED results are reused. An interrupted node is re-run only if it is read-only or idempotent. Otherwise it waits for approval.

## Security model

Implemented as described in [SECURITY.md](SECURITY.md); the sandbox for `code.python` is planned (PR 10). In short:

- The trusted policy lives in `ael.toml`, outside the workflow. A workflow's `permissions` can only narrow it.
- Effect classes `write`, `irreversible` and `external` can require approval by policy.
- No capability executes code on the host. `code.python` (PR 10) runs only inside a Docker container with no network, a read-only root and resource limits.
- LLM-generated source is untrusted input. It goes through the same checker as hand-written source and cannot raise its own permissions.
