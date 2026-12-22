# AEL architecture

> Status: the front end, the type system, the capability registry and the checker
> are implemented. Every other component below is the **design** for later PRs (see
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
| Lowering | `ael.ir` | checked AST → IR graph (`ael-ir/1` JSON) | PR 3 |
| Running | `ael.runtime` | IR + inputs + policy → run record | PR 4 |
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
| E03xx | capabilities and permissions (static now; resource checks in PR 5) |
| W02xx | checker warnings |
| E04xx | IR / lowering (PR 3) |

The parser recovers at statement boundaries, so one run lists several errors. This
matters for the repair loop: the planner fixes all of them in one round instead of
one per round. `ael check --json` gives the same data in machine-readable form.

## Planned IR (PR 3)

The IR is a graph of nodes: `step`, `let`, `verify`, `region.if`, `region.foreach`,
`region.parallel` and `output`. Each node carries:

- its typed inputs, as expressions over other node ids;
- its capability reference and version;
- its effect class and idempotency;
- retry, timeout and verification;
- its data and order edges.

The document is JSON with `"version": "ael-ir/1"`. The runtime rejects versions it
does not understand.

## Planned runtime (PR 4–6)

- **Node states:** PENDING, READY, RUNNING, SUCCEEDED, FAILED, SKIPPED, CANCELLED, WAITING_FOR_APPROVAL.
- **Scheduling:** a node becomes READY when all its edges are satisfied. Read-only nodes run concurrently, up to a worker limit. A resource semaphore (`gpu=1`) serialises model calls.
- **Retries:** governed by the step's `retry` block. Permission and validation errors are never retried.
- **Checkpoints:** a checkpoint is written after every node. On resume, SUCCEEDED results are reused. An interrupted node is re-run only if it is read-only or idempotent. Otherwise it waits for approval.

## Planned security model (PR 5, PR 10)

- The trusted policy lives in `ael.toml`, outside the workflow. A workflow's `permissions` can only narrow it.
- Effect classes `write`, `irreversible` and `external` can require approval by policy.
- No capability executes code on the host. `code.python` (PR 10) runs only inside a Docker container with no network, a read-only root and resource limits.
- LLM-generated source is untrusted input. It goes through the same checker as hand-written source and cannot raise its own permissions.
