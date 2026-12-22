# AEL architecture

> Status: the front end, the type system, the capability registry, the checker,
> lowering to IR, the runtime and the run store are implemented. Every other component below is the **design** for later PRs (see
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
| Persisting | `ael.store` | runs, checkpoints, events, approvals ↔ SQLite / Postgres | implemented |
| Planning | `ael.planner` | natural language → source (repaired until it checks) | implemented |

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

## Runtime and persistence

Specified in [RUNTIME_SPEC.md](RUNTIME_SPEC.md). In short:

- **Scheduling:** a node starts when all its dependencies are terminal. Independent nodes run concurrently, up to a worker limit. A resource semaphore (`gpu=1`) serialises model calls.
- **Retries:** governed by the step's `retry` block. Permission and validation errors are never retried.
- **Checkpoints:** every node transition and event is written to the store as it happens. Each step's checkpoint carries a hash of its arguments and its result.
- **Resume** re-executes the stored IR deterministically and reuses every checkpoint whose arguments match. That is the event-history approach of durable-execution engines, applied per node. An interrupted node with a non-idempotent effect waits for approval instead of running again.
- **Replay** serves every result from checkpoints and calls nothing, which checks that a recording is complete and the workflow deterministic.
- **Models** are capabilities like any other (`ael.models`, `ael.capabilities.impl.llm`). Their results are recorded, which is what keeps execution deterministic while reasoning stays in the models: a resumed or replayed run reuses what a model said, and never asks again.

- **Agents** (`ael.runtime.agent`): a model-backed agent is a loop the runtime drives. Each model turn is recorded like a step, and each tool call the model asks for is executed *as* a step, with the same permission checks, approvals and checkpoints. The model decides what to do next; the runtime decides whether it may, and records what happened.

The store is an interface (`ael.store.Store`) with one SQL implementation for SQLite and Postgres. The runtime only calls it; it never queries the store to decide what a workflow may do, apart from approvals already given for identical arguments.

## Security model

Implemented as described in [SECURITY.md](SECURITY.md). In short:

- The trusted policy lives in `ael.toml`, outside the workflow. A workflow's `permissions` can only narrow it.
- Effect classes `write`, `irreversible` and `external` can require approval by policy.
- No capability executes code on the host. `code.python` runs only inside a fresh Docker container with no network, no host files, a read-only root and resource limits from the policy (`ael.sandbox`).
- `web.fetch` (`ael.web`) obeys robots.txt, spaces out requests per host, refuses private addresses and checks every redirect against the grants. `browser.fetch` (`ael.browser`) applies the same rules to every request a rendered page makes.
- MCP tools (`ael.mcp`) become capabilities through synced manifests, pinned by schema hash; their effects are the operator's decision, not the server's claim.
- LLM-generated source is untrusted input. It goes through the same checker as hand-written source and cannot raise its own permissions.
