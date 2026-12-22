# AEL roadmap

AEL ships as a series of small pull requests. Each one leaves the tree working and
tested, and each one is useful by itself. This file is the plan. It is updated as
PRs land, so the **Status** column is the source of truth for what is implemented.

| PR | Scope | Status |
|----|-------|--------|
| 1 | Design docs, lexer, parser, typed AST, diagnostics, `ael check` (syntax only), `ael ast` | done (#4) |
| 2 | Type system, capability contract and manifest, registry, semantic checker, `ael capabilities list/describe` | done (#6) |
| 3 | Versioned JSON IR, lowering, effect ordering, `ael compile / ir / plan / visualize` (Mermaid) | done (#7) |
| 4 | Runtime core: scheduler, node states, retries, timeouts, verification, if / for each / parallel, cancellation, mock capabilities, `ael run`, 3 runnable examples | done (#8) |
| 5 | Policy file (`ael.toml`), permissions and approvals, real `filesystem.*`, `document.*`, `data.*` capabilities | done (#9): v0.1 |
| 6 | Persistence (SQLite, then Postgres), per-node checkpoints, `resume / approve / inspect / replay` | done (#10): v0.2 |
| 7 | Local AI capabilities: Ollama adapter, model roles, GPU semaphore, `llm.*`, embeddings, vector ranking | done (#11): v0.3 |
| 8 | Planner: natural language to AEL source, with a compile-and-repair loop, JSON-outline fallback and an eval set | done (#12): v0.4 |
| 9 | Agents: model-backed agents (deterministic ones and sub-workflows exist since PR 4), budgets, permission intersection, tool calls as checkpointed steps | done (#13): v0.5 |
| 10 | Sandboxed `code.python` (Docker, no network); `web.fetch` with robots.txt and rate limits | done (#14): v0.6 |
| 11 | Optional Playwright browser, directory watch and ingestion, MCP capability bridge | **this PR: v0.7** |
| later | LSP and syntax highlighting, Xeno integration (run workflows from chat), agent memory, MCP over HTTP | idea |

The v0.1 acceptance criteria are:

- A hand-written `.ael` file with inputs, capability calls, data passing, dependencies, conditionals, failure handling and verification.
- The CLI commands check, compile, ir, plan and run.
- Three end-to-end examples: sequential, conditional and parallel.
- At least one real local capability.
- A green test suite.

PR 5 completed all of these. `tests/test_real_capabilities.py` runs the three examples against real files. PRs 6–11 build on that release.

## Research behind the design

| Finding | Source | Consequence for AEL |
|---|---|---|
| Open models write executable code actions better than JSON tool calls, by up to 20 points of success rate. Loops and variables help. | CodeAct, Wang et al. 2024, <https://arxiv.org/abs/2402.01030> | The planner writes a small language, not JSON. That language stays **declarative and bounded**, so it can be validated before anything runs, unlike CodeAct's raw Python. |
| Code-style actions are more reliable when they are wrapped in structured output and parsed strictly. | Hugging Face, "Structured CodeAgent", <https://huggingface.co/blog/structured-codeagent> | Strict parser and machine-readable diagnostics (`ael check --json`). The repair loop feeds errors back with spans and hints. |
| llama.cpp supports GBNF grammars. **The Ollama build in this stack ignores a `grammar` field**: both the top-level field and the options variant were tested. Ollama does enforce a JSON Schema passed in `format`. | llama.cpp `grammars/README.md`; local test against `xeno-ollama` | Planner order: generate source, then compile, then repair (at most N rounds). If that fails, generate the **AST as JSON** under a JSON Schema and pretty-print it back to source. Grammar-constrained decoding is optional later, by calling llama-server directly. |
| State machines with retriers matched in order, a default of 3 attempts, and errors that are never retried. | AWS Step Functions error handling, <https://docs.aws.amazon.com/step-functions/latest/dg/concepts-error-handling.html> | `retry { attempts, backoff, delay, max_delay, on: [error, timeout, verification] }`. Permission denials and validation errors are never retried. |
| try/catch, structured errors (RFC 7807-like), retry policies in a declarative workflow DSL. | CNCF Serverless Workflow spec, <https://serverlessworkflow.io/> | Errors are typed records (`type`, `message`, `node`, `attempt`). Failure handling is `on_failure: continue`, combined with `failed(step)` and `error(step)` in expressions. |
| Tool contracts use JSON Schema input and output plus behaviour hints: readOnly, destructive, idempotent, openWorld. | MCP tools spec, <https://modelcontextprotocol.io/specification/latest/server/tools> | Capabilities declare input and output types and an **effect class** (read / write / irreversible / external) plus `idempotent`. This maps one-to-one onto MCP annotations, so an MCP bridge (PR 11) is a thin adapter. |
| A configuration language can be deterministic and hermetic: no unbounded loops, no recursion, no ambient I/O. | Starlark spec, <https://github.com/bazelbuild/starlark/blob/master/spec.md> | `for each` needs a bounded iterable and accepts a `limit`. There is no `while` and no recursion. Builtins are pure. All I/O goes through capabilities. |
| Durable execution records an event history. Replay re-uses recorded activity results. | Temporal event history, <https://docs.temporal.io/encyclopedia/event-history> | Each node is checkpointed with its inputs hash and result. Resume re-uses successful nodes. Interrupted side effects are **not** re-run blindly: they go to `WAITING_FOR_APPROVAL` unless idempotent. |
| robots.txt: a 4xx answer means "no rules"; 5xx or no answer means "assume complete disallow"; follow at least 5 redirects; cache for at most 24 hours. | RFC 9309, Robots Exclusion Protocol, <https://www.rfc-editor.org/rfc/rfc9309> | `web.fetch` follows these rules, with one stricter choice: 401 and 403 count as "access restricted" and block fetching. |
| SSRF: check the address a host resolves to, block private and local ranges, and beware of DNS rebinding between the check and the connection. | OWASP SSRF Prevention Cheat Sheet, <https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html> | Private addresses are refused by default. The checked address is the one connected to, and every redirect hop is checked again. |
| Containers share the host kernel. Isolation comes from namespaces, cgroups, dropped capabilities, seccomp and `no-new-privileges`. | Docker Engine security, <https://docs.docker.com/engine/security/> | `code.python` uses every one of these plus `--network none`, a read-only root, no mounts and resource limits. SECURITY.md says plainly that a VM-backed runtime is needed for hostile code. |

## Design decisions

These are fixed for v0.1. Changing one needs a note here.

- **Braces syntax.** Whitespace is insignificant. LLMs emit balanced braces more reliably than significant indentation.
- **Steps are named by their output.** `step files { use filesystem.scan ... }` binds `files`. There is no separate `output:` key.
- **Dataflow by default, source order for effects.** Read-only steps run as soon as their inputs are ready. Steps with effects run in source order unless they are inside `parallel { }`. `after: [a, b]` adds an explicit edge.
- **Regions, not gotos.** `if` / `else`, `for each ... limit N [parallel K]` and `parallel` lower to nested regions in a DAG IR. A step inside a branch has type `T?` outside it. A step inside a loop is a `List<T>` outside it.
- **Verification is part of the language.** It covers `verify { expect <expr>, "msg" }`, `check <cap> { args } expect <expr>` (inside a check, `result` is the capability's output) and standalone `verify name { }` nodes.
- **Capabilities are data.** A manifest declares each one (name, version, input and output types, effect, idempotent, permissions, timeout), written in AEL type syntax (`List<File>`). Nothing in the compiler names a specific capability. `use cap@1` pins a major version.
- **Permissions only shrink.** A workflow's `permissions` must be a subset of the trusted runtime policy. Sub-agents get the intersection. No source text can grant permissions.
- **Execution and reasoning are separate.** The runtime is deterministic. LLM calls are ordinary capabilities with recorded results. The planner only produces source, which then goes through the same checks as hand-written code.
- **Small core.** The core uses only the standard library. Optional extras (for example `pypdf` for PDFs, `psycopg` for Postgres) are imported lazily and reported clearly when missing.

## PR 11 scope (this PR): v0.7

- **MCP bridge** (`src/ael/mcp.py`, docs/MCP.md):
  - servers in the policy (`[mcp.servers.NAME]`, stdio only, a minimal environment);
  - `ael mcp sync / list`: tools become capabilities `mcp.<server>.<tool>`, with types from their JSON Schema, the scope `mcp.<server>`, and effects from the policy (the server's annotations count only if trusted, otherwise `external`);
  - input schemas pinned by hash (`McpContractChanged`);
  - contracts can carry a `binding` for their implementation.
  - Example: `examples/mcp/`, with a standard-library notes server.
- **Directory watching** (`src/ael/watch.py`): `ael watch DIR FILE --file-input NAME`. It polls; a file is handled once it has settled, and each content once (by SHA-256). State is kept per watch, failed files are not retried until they change, and the directory must be granted.
- **Browser** (`src/ael/browser.py`): an optional `browser.fetch` (`pip install 'ael[browser]'`) under the scope `web.browse`. Every request a page makes is gated by grant, method (GET/HEAD), private-address rule and robots.txt. Settings come from `[browser]`.
- Fix: a contract input typed `Any?` is optional, as written. It was required, because `Any?` reduces to `Any`.

Not verified in this PR: `browser.fetch` against a real Chromium. Playwright was not installed, and the tests drive the same code through a fake Playwright.

Out of scope: MCP's HTTP transport, resources and prompts; filesystem events (inotify) instead of polling.

## PR 10 scope: v0.6

- `src/ael/sandbox.py` and the `code.python` capability:
  - a fresh container per call: no network, no mounts, a read-only root, `nobody`, all capabilities dropped;
  - memory, CPU, process, file and time limits from the policy's `[sandbox]` section;
  - data in and out as JSON over stdin and stdout, with output capped at both ends;
  - the image is never pulled.
- `src/ael/web.py` and the `web.fetch` capability:
  - robots.txt per RFC 9309, cached, with `Crawl-delay`;
  - per-host spacing; private addresses refused, with the checked address pinned for the connection;
  - every redirect checked against the grants; text only; a capped body.
- Permissions: `web.*` grants are URL patterns (host, `*.` subdomains, scheme + host + path prefix), with matching and intersection.
- Policy: `[sandbox]` and `[web]`; `ael policy` shows them when the scopes are granted. Implementations get the policy through `ctx.policy`.
- Example: `examples/page_report.ael`. The example policy asks before running code.
- Tests: URL patterns; robots.txt rules and status codes; pacing; private addresses; redirects; content handling, all against a local server. The sandbox is tested both with a fake `docker` and for real (no network, read-only root, memory, processes, time, output caps, cleanup).

Out of scope: other languages, packages inside the sandbox (use an image that has them), files mounted into the sandbox (read them with `filesystem.read` and pass them as `input`), and a shared rate limit across processes.

## PR 9 scope: v0.5

- `src/ael/runtime/agent.py`: the agent loop.
  - The prompt is generated from the tools' contracts.
  - Each turn's reply is constrained to a tool call or a final result, and is checked again on arrival.
  - Tool calls run as ordinary steps (`q/toolN`): permissions, approvals, `read_only`, checkpoints.
  - Errors and rejections go back to the model.
  - Budgets for turns, tool calls, model calls and tokens; a timeout; the last turn can only finish.
  - Turns are checkpointed by conversation (`q/turnN`), so an agent can pause for approval and resume without asking the model again.
- IR: agents carry `tool_types`, the typed signature of each tool.
- Store: the IR is stored in its key order, so a resumed run builds the same prompts.
- Checker: E0241 (unknown memory mode). CLI: agent turns in the progress output.
- Example: `examples/research_agent.ael`, run against a real local model.
- Tests: a fake model server covering the loop, rejections, permission denials, budgets, timeout, approval and resume, replay, and read_only.

Out of scope: agent memory (`memory: read` / `read_write`), several tool calls per turn, letting the planner write agents.

## PR 8 scope: v0.4

- `src/ael/planner/`:
  - the prompt (language reference, scopes, a catalog generated from the registry, builtins);
  - the draft loop: source, then check, then repair; then a JSON outline under a JSON Schema, rendered to source;
  - synthesized implementations for dry runs;
  - the eval set and its scorer.
- Checker: hints for the mistakes the eval found (comprehensions, capabilities used as scopes, bare input names, fields on primitives, quoted schema names, a file's content). Parser: `parses_as_expression`.
- Runtime: `RunOptions.dry_run`, which refuses real implementations and skips value checks on sample arguments.
- CLI: `ael draft`, `ael eval`, `ael run --dry-run`.
- Docs: PLANNER.md, with eval results measured on the local model.

Out of scope: drafting agents (PR 9), and running a draft automatically.

## PR 7 scope: v0.3

- `src/ael/models/`:
  - model roles from the policy's `[models]` section;
  - a standard-library client for Ollama and for OpenAI-compatible local servers;
  - IR type → JSON Schema conversion, and fitting replies back to the type;
  - a local-only rule (public addresses refused unless `allow_remote`).
- Capabilities: `llm.generate`, `llm.classify`, `llm.embed`, a real `data.extract`, and the pure `vector.rank`. All use greedy decoding with a fixed seed, and reasoning is opt-in. Structured output is constrained by the server and validated again. Input that is too long is refused rather than truncated.
- Language: schema fields can carry a description (`total: Float "amount due"`). Schema defaults and descriptions are kept in the IR.
- CLI: `ael models [--check]`; `ael policy` shows the roles.
- Example: `examples/ask_documents.ael`, retrieval with local models.
- Docs: MODELS.md.
- Tests: a fake Ollama / OpenAI server covering requests, errors, schemas, the GPU limit and the examples. The examples were also run against real local models.

Out of scope: a persistent vector index (embeddings are recorded per run; ranking is in memory), streaming, and model-backed agents (PR 9).

## PR 6 scope: v0.2

- `src/ael/store/`: the run store. One SQL schema (runs, nodes, events, approvals) for SQLite (standard library, WAL) and Postgres (optional `psycopg`, own schema). Selected by URL: `--store`, `$AEL_STORE`, default `sqlite:///.ael/runs.sqlite3`.
- Runtime:
  - every event and node transition is written as it happens; a write failure stops the run (`PersistenceError`);
  - per-node checkpoints with an arguments hash, and the result;
  - resume: deterministic re-execution of the stored IR that reuses checkpoints with matching arguments;
  - an interrupted, or changed, non-idempotent effect needs approval before it runs again;
  - approvals are stored per node and argument hash; with nobody to ask, the run pauses (`waiting`) instead of failing;
  - replay from checkpoints only, with divergence detection;
  - `ctx.idempotency_key` for implementations.
- CLI: `ael runs`, `ael inspect`, `ael approve`, `ael resume`, `ael replay`; `ael run --store / --no-store`; exit code 3 for a waiting run.
- Tests: the store, checkpoints, resume, approvals (pause, deny, prompt), interrupted effects, replay (match, reproduced failure, divergence) and the CLI. The Postgres test runs when `AEL_TEST_POSTGRES` names a throwaway database.

Out of scope: running workflows in the background or on a schedule (a service is a later idea); a store shared by several machines at once.

## PR 5 scope: v0.1

- `src/ael/policy.py`: the trusted `ael.toml`, which sets permissions (paths relative to the file), approvals, limits and resources. It is read from the current directory only; without one, everything is denied.
- `src/ael/permissions.py`: permission sets with realpath-based path checks and intersection.
- Runtime:
  - effective permissions = policy ∩ workflow, then ∩ callee for sub-workflows and agents;
  - a check before the run that every required scope is non-empty;
  - checks on actual argument values before every call (`PermissionDenied`);
  - a run-time `read_only` gate;
  - approvals (`WAITING_FOR_APPROVAL`) through a pluggable approver.
- Real capabilities:
  - `filesystem.scan`, `read`, `exists`, `stat`, `write`, `copy` and `delete`: symlink-safe, atomic, idempotent writes, no silent overwrites;
  - `document.extract_text` for text formats, HTML, and PDF (with the optional `pypdf`).
- CLI: `ael run --policy/--yes`, an interactive approval prompt, policy limits, and `ael policy`.
- Examples run for real from `examples/`, with `examples/ael.toml` and `examples/data/`.
- Docs: SECURITY.md.

Out of scope: persistence (PR 6) and model-backed capabilities (PR 7).

## PR 4 scope

- `src/ael/runtime/`:
  - an asyncio scheduler over the IR graphs, with worker and resource limits (`gpu` = 1);
  - node states and fail-fast cancellation;
  - retries with deterministic backoff, timeouts, verification (`expect` and `check`) and enforcement of contract result types;
  - `if`, bounded `for each` (ordered results, `parallel N`) and `parallel`;
  - sub-workflows and deterministic agents;
  - input validation, a run timeout, an event stream and a run record.
- Bindings: manifest `implementation` fields (allow-listed module prefixes), a `MockProvider` (fixed results, sequences, errors, cases, delays, `{{arg}}` templates) and Python `bind()`.
- Real implementations of the pure capabilities `data.hash`, `data.parse_json` and `data.to_json`.
- `ael run` with inputs (`-i`, `--inputs`), mocks, progress output, `--json`, and exit codes 0, 1, 2 and 130.
- The three examples run end to end with the mock files in `examples/mocks/`.

Out of scope for PR 4:

- permission enforcement on values, and approvals (PR 5);
- real filesystem and document capabilities (PR 5);
- persistence (PR 6);
- model-backed capabilities and agents (PR 7 and PR 9).

## PR 3 scope

- `src/ael/ir.py`: lowers a checked module to `ael-ir/1` (see IR.md). It covers:
  - graphs with region nodes;
  - data, completion and order dependencies;
  - effect-hazard ordering per resource family, with none inside `parallel`;
  - pinned contracts, argument defaults, timeouts, retries and types;
  - a structural validator.
- `src/ael/plan.py`: the execution plan (stages, concurrency, side effects, permissions) and a Mermaid flowchart, both rendered from the IR alone.
- CLI: `ael compile [-o]`, `ael ir`, `ael plan`, `ael visualize`. `plan` and `visualize` also accept an IR `.json` file, which is validated first.

Out of scope for PR 3 is executing the IR (PR 4).

## PR 2 scope

- `src/ael/types.py`: types, structural assignability, optional values, unification.
- `src/ael/capabilities/`: contracts, a validated JSON manifest format, a registry with version pins, and the built-in contracts for `filesystem.*`, `document.extract_text` and `data.*`. See CAPABILITIES.md.
- `src/ael/builtins.py`: the pure expression functions, each with a type rule and an implementation.
- `src/ael/checker.py`:
  - name resolution, with top-to-bottom binding and region typing (`T?` / `List<T>`);
  - argument and type checks against contracts;
  - verify clauses;
  - sub-workflow and agent calls, and recursion detection;
  - static permission checks (scopes, presets, effects);
  - warnings.
- CLI: `ael check` now runs the full checker (`--syntax-only` keeps the PR 1 behaviour, `--manifest` adds manifests); `ael capabilities list|describe`; `ael builtins`.

Out of scope for PR 2: the IR, executing anything, and checking resource values (paths) against grants. Those come in PRs 3–5.

## PR 1 scope

- `docs/`: this roadmap, `ARCHITECTURE.md` and `LANGUAGE_SPEC.md`. Planned parts are marked as planned.
- `src/ael/diagnostics.py`: spans, error codes, hints, rustc-style rendering and JSON output.
- `src/ael/lexer.py`: tokens, durations, string interpolation, triple-quoted strings.
- `src/ael/parser.py`: recursive descent with error recovery, so one run reports several errors.
- `src/ael/ast.py`: typed dataclasses.
- `src/ael/cli.py`: `ael check` (syntax only) and `ael ast`.
- `examples/`: sequential, conditional and parallel workflows. They are **syntax-checked only** until PR 4 adds the runtime.
- `tests/`: lexer, parser (including the error codes), CLI.

Out of scope for PR 1 were name resolution, type checking, capability lookup and anything that executes.
