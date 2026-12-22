# AEL runtime specification

The runtime executes an `ael-ir/1` document (see IR.md). It never sees source
code. It does exactly what the compiled graph says, and every failure ends up as
a typed error record.

> **Implemented (PR 4 and PR 5):**
> - scheduling, node states, retries with backoff, timeouts and verification;
> - `if`, bounded `for each` and `parallel`, with fail-fast cancellation;
> - result types checked against capability contracts;
> - sub-workflows and deterministic agents;
> - mocks, the pure `data.*` capabilities, and `ael run`;
> - the policy file, permission narrowing, checks on actual argument values, and approvals (see SECURITY.md);
> - real `filesystem.*` and `document.extract_text` capabilities.
>
> **Not yet:**
> - persistence and resume (PR 6);
> - model-backed capabilities (PR 7) and agents (PR 9).

```bash
cd examples
ael run summarize_documents.ael -i directory=data/docs     # real files, under ./ael.toml
ael run flow.ael --inputs inputs.json --json --policy my.toml
```

## Before a run starts

1. The IR is validated: version, structure, dependency targets and pinned contracts.
2. Inputs are checked against the declared types. Unknown inputs, missing required inputs and type mismatches are `InputError`s. Defaults are evaluated.
3. Every capability the workflow could call is resolved to an implementation. This covers sub-workflows, deterministic agents and `check` clauses. If any is missing, the run **does not start** (`ImplementationMissing`).
4. The workflow's permissions are narrowed against the policy (see SECURITY.md). If a scope the workflow needs ends up empty, the run does not start (`PermissionDenied`).

## Scheduling

- A node starts when every node in its `deps` has reached a terminal state.
- Independent nodes run concurrently. Concurrency is limited by:
  - a worker pool for capability calls (`--max-workers`, default 4);
  - one semaphore per resource named in a contract (`gpu` defaults to 1).
- Region nodes run their inner graphs with the same rules.
- `for each` runs up to `parallel` iterations at a time (default 1, which runs them in order). Results are collected **in item order**, whatever the completion order. A list longer than the loop's `limit` fails the loop with `LimitExceeded`; it is never silently truncated. Loops without a limit are capped at 1000.
- `if` runs one branch. Every node of the other branch is marked `SKIPPED`, and its names evaluate to `null`.

## Node states

| State | Meaning |
|---|---|
| `PENDING` | Waiting for its dependencies. |
| `RUNNING` | In progress. |
| `SUCCEEDED` | Finished; its result is recorded. |
| `FAILED` | Failed after its last attempt. With `on_failure: continue` the run goes on, the result is `null`, and `failed(x)` / `error(x)` report the failure. |
| `SKIPPED` | In a branch that was not taken. |
| `CANCELLED` | Stopped, or never started, because the run failed, was cancelled or timed out. |
| `WAITING_FOR_APPROVAL` | The policy requires approval for this effect, and the approver has not answered yet. A denial fails the step with `ApprovalDenied`. |

**Fail-fast.** The first failure not covered by `on_failure: continue` stops the
run. Running nodes are cancelled, nodes that never started are marked
`CANCELLED`, and the run's status is `failed`, with that node's error record.

## Steps

Before the first attempt, the runtime:

- rejects any effect inside a `read_only` workflow;
- asks for approval if the policy requires it.

Then, for each attempt, the runtime:

1. evaluates the arguments (an `EvaluationError` is never retried);
2. checks every argument a permission applies to against the effective permissions (`PermissionDenied`, never retried), then calls the implementation under the step's timeout, holding a worker slot and the contract's resources;
3. checks the result against the contract's output type (`ContractViolation`, never retried);
4. runs the step's `verify` clauses, with the step's name bound to its result.

**Retries.** A failed attempt is retried when all of these hold:

- the error is retryable;
- its kind (`error`, `timeout` or `verification`) is in `retry.on`;
- attempts remain.

The delay is `delay` for fixed backoff, or `delay × 2^(attempt-1)` for
exponential backoff, capped at `max_delay`. There is no jitter, so runs are
reproducible. A failing sub-workflow is never retried automatically, because its
side effects may already have happened.

**Verification.**

- `expect` must evaluate to exactly `true`. Otherwise its message, or `expected <expr>`, becomes a `VerificationFailed` error.
- A `check` calls a read-only capability. It passes if its `expect` is true, with `result` bound to the output; without an `expect`, it passes if the result is `true`.
- A standalone `verify` node fails the run.

## Errors

Every error is a record of the form `{"type", "message", "step", "attempt"}`.
The same record is returned by `error(step)` and stored on the node.

| Type | Retryable | Raised when |
|---|---|---|
| `CapabilityError` (or a capability-defined type) | yes, unless the capability says otherwise | an implementation reports a failure |
| `ImplementationError` | yes | an implementation raised an unexpected exception |
| `Timeout` | yes | a step exceeded its timeout |
| `VerificationFailed` | yes, if `verification` is in `retry.on` | an `expect` or `check` failed |
| `ContractViolation` | no | a result does not match the contract, or an output does not match its type |
| `EvaluationError` | no | for example an index out of range, or a division by zero |
| `LimitExceeded` | no | a loop is over its limit, or sub-workflows are nested too deeply |
| `PermissionDenied`, `ApprovalDenied` | no | a resource is outside the grants, or approval was refused |
| `InputError`, `ImplementationMissing` | no | before the run starts |
| `RunTimeout`, `Cancelled` | no | for the whole run |

## Implementations

An implementation is `fn(args: dict, ctx: CallContext)`. It may be sync, in which
case it runs in a worker thread, or async. It returns JSON-like data.

To fail, it raises `ael.runtime.CapabilityError(message, type=..., retryable=...)`.

The `ctx` argument carries:

- `run_id`;
- `node`, the path of the node;
- `capability`, the exact reference;
- `attempt`;
- the pinned `contract`;
- `log(message)`, which writes to the event stream;
- the effective `permissions`, `workdir` and `limits`;
- `resolve(path)`, which turns a relative path absolute;
- `allowed(scope, path)` and `require(scope, path)`, for re-checking extra resources.

There are three ways to bind an implementation:

- **A manifest's `implementation` field** (`module:function`). It is imported only from an allowed module prefix, `ael.capabilities.impl.` by default. Mocks and `bind()` take precedence over these, so a mock can stand in for a real capability.
- **A mock file** (`--mock`). A mock can return a fixed result, a sequence of results, errors for the first N calls, or a result chosen by an argument's value. It can also add a delay. String values can insert an argument with `{{arg}}`. See `ael.runtime.MockProvider`.
- **`Bindings.bind(name, fn, version=None)`** from Python.

## Run record

`RunResult.to_dict()`, or `ael run --json`, contains:

- the run id, workflow, status, outputs and error;
- per-node records: path, state, call, attempts, timing, error and result;
- the event stream.

**Events:** `run_started`, `permissions` (what each workflow was granted),
`node_started`, `node_succeeded`, `node_failed`, `node_retry`, `node_skipped`,
`node_cancelled`, `approval_requested`, `approval_granted`, `approval_denied`,
`capability_log` and `run_finished`. Each event carries `t_ms`, the time since the start of the run.

Persistence (PR 6) will store this record and use it to resume a run.

**Node paths.** Loop iterations are written `for#1[2]/text`, and nodes inside a
sub-workflow call `call/inner_step`.
