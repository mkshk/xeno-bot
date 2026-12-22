# AEL runtime specification

The runtime executes an `ael-ir/1` document (see IR.md). It never sees source
code. It does exactly what the compiled graph says, and every failure ends up as
a typed error record.

> **Implemented (PR 4 to PR 11):**
> - scheduling, node states, retries with backoff, timeouts and verification;
> - `if`, bounded `for each` and `parallel`, with fail-fast cancellation;
> - result types checked against capability contracts;
> - sub-workflows, deterministic agents, and model-backed agents with budgets (see "Agents");
> - mocks, the pure `data.*` capabilities, and `ael run`;
> - the policy file, permission narrowing, checks on actual argument values, and approvals (see SECURITY.md);
> - real `filesystem.*` and `document.extract_text` capabilities;
> - persistence: a run store (SQLite, or Postgres with `ael[postgres]`), per-node checkpoints, approvals
>   that wait in the store, `ael runs / inspect / approve / resume / replay`;
> - local model capabilities (`llm.*`, `data.extract`, `vector.rank`), with roles from the policy (see MODELS.md);
> - dry runs (`ael run --dry-run`), on synthesized results;
> - `code.python` in a Docker sandbox and `web.fetch` under robots.txt (see SECURITY.md);
> - `browser.fetch` (optional), MCP tools as capabilities (MCP.md), and `ael watch` for directories.
>
> **Not yet:** agent memory.

```bash
cd examples
ael run summarize_documents.ael -i directory=data/docs     # real files, under ./ael.toml
ael run flow.ael --inputs inputs.json --json --policy my.toml
```

## Before a run starts

1. The IR is validated: version, structure, dependency targets and pinned contracts.
2. Inputs are checked against the declared types. Unknown inputs, missing required inputs and type mismatches are `InputError`s. Defaults are evaluated.
3. Every capability the workflow could call is resolved to an implementation. This covers sub-workflows, deterministic agents, the tools of model-backed agents and `check` clauses. If any is missing, the run **does not start** (`ImplementationMissing`).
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
| `WAITING_FOR_APPROVAL` | The step needs approval (from the policy, or because an earlier execution was interrupted, see Persistence) and nobody has answered yet. With a store and no one to ask, the run pauses here. A denial fails the step with `ApprovalDenied`. |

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
| `ReplayDiverged` | no | a replay reached a node without a matching checkpoint |
| `PersistenceError` | no | the run store could not be written; the run stops rather than go on unrecorded |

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
- `idempotency_key`, `RUN:NODE:HASH`: the same for every attempt and every resume of the same call with the same arguments. Pass it to external services that de-duplicate requests;
- the effective `permissions`, `workdir` and `limits`;
- `models`, the policy's model roles (`None` without a `[models]` section);
- `resolve(path)`, which turns a relative path absolute;
- `allowed(scope, path)` and `require(scope, path)`, for re-checking extra resources.

There are three ways to bind an implementation:

- **A manifest's `implementation` field** (`module:function`). It is imported only from an allowed module prefix, `ael.capabilities.impl.` by default. Mocks and `bind()` take precedence over these, so a mock can stand in for a real capability.
- **A mock file** (`--mock`). A mock can return a fixed result, a sequence of results, errors for the first N calls, or a result chosen by an argument's value. It can also add a delay. String values can insert an argument with `{{arg}}`. See `ael.runtime.MockProvider`.
- **`Bindings.bind(name, fn, version=None)`** from Python.

## Run record

`RunResult.to_dict()`, or `ael run --json`, contains:

- the run id, workflow, status (`succeeded`, `failed`, `cancelled` or `waiting`), mode (`run`, `resume` or `replay`), execution number, outputs and error;
- per-node records: path, state, call, attempts, timing, error, result, and `restored` when the result came from a checkpoint;
- the event stream.

**Events:** `run_started`, `permissions` (what each workflow was granted),
`node_started`, `node_succeeded` (with `restored: true` for a checkpoint),
`node_failed`, `node_retry`, `node_skipped`, `node_cancelled`,
`approval_requested`, `approval_granted`, `approval_denied`,
`approval_pending`, `capability_log`, `agent_started`, `agent_turn`,
`agent_finished` and `run_finished`. Each event carries
`t_ms`, the time since the start of that execution.

**Node paths.** Loop iterations are written `for#1[2]/text`, and nodes inside a
sub-workflow call `call/inner_step`. The turns and tool calls of an agent called by
step `q` are `q/turn1`, `q/tool1`, `q/turn2`, and so on. Paths are deterministic, which is what
lets a resumed run find its checkpoints.

## Agents

A step that calls a deterministic agent (`workflow:`) runs that workflow, like
`use workflow.name`. A step that calls a model-backed agent (`objective:`) runs
a loop of model turns, driven by the runtime (`ael.runtime.agent`):

1. The prompt lists the agent's tools, generated from their contracts
   (description, effect, arguments with types and defaults, result type), and
   then its instructions, objective, context, inputs, the result type, and the
   number of turns.
2. Each turn is one call to the agent's model role. The reply is constrained
   by a JSON Schema to `{"action": "call", "tool", "args"}`, with arguments
   typed from the tool's contract, or to `{"action": "finish", "result"}` with
   the agent's output type. Decoding is greedy with the policy's seed, reasoning
   is off unless the role turns it on, and a reply is capped at 2048 tokens.
3. A call is checked against the tool's contract (known tool, known
   arguments, required ones present, types), with defaults filled in. It then
   runs as an ordinary step at `<step>/toolN`, with permission checks against the
   actual arguments, `read_only`, approvals, the contract's timeout, result
   checks and a checkpoint. A tool is never retried by the runtime.
4. What happened goes back to the model as the next message: the result as
   JSON (cut at 4,000 characters, with a marker giving the full length), or the
   error type and message. Rejected replies and denied calls are reported in
   the same way.
5. A `finish` result is fitted to the output type (record defaults filled in)
   and checked. If it does not conform, the model is told why and can try
   again.

**Limits.** `max_iterations` is the number of turns. On the last turn, and
once `budget.tool_calls` is spent, the schema offers only `finish`.
`budget.model_calls` lowers the turn limit. If the total tokens (input plus
output) exceed `budget.tokens`, or the conversation grows past the role's
`max_input_chars`, the agent fails with `LimitExceeded`. So does an agent
that has not produced a valid result by its last turn. The agent's `timeout`
and the step's `timeout` both apply (`Timeout`).

**Permissions.** The tools get the caller's permissions narrowed by the
agent's `permissions`, if it declares any. A `read_only` agent, or an agent
called from a `read_only` workflow, cannot run a tool whose effect is not
`read`, even in hand-written IR.

**Failure.** A failed agent fails its step with the error's type, and that
step is not retried, because tools may have had effects. Errors of single
tools do not fail the agent: the model hears about them.

**Checkpoints.** Each turn is recorded at `<step>/turnN`. Its key is the role
and the whole conversation so far, including tool results. On resume, a turn
with the same conversation is taken from its checkpoint, and so is a tool call
with the same arguments. An agent paused for approval therefore continues where
it stopped, without asking the model again. If a tool result has changed, the
conversation differs and the model is asked again from that turn on. A finished
agent step is restored as a whole, like any step, and so is a failed one in a
replay. Replay does not re-run the turns of a recorded agent.

**Dry runs** return a sample of the agent's output type without calling the
model or the tools.

**Events:** `agent_started`, `agent_turn` (turn, action, tool, tokens so far,
and a `problem` when the reply was rejected) and `agent_finished`. Model calls
are logged as `capability_log` with the token counts.

**Not implemented:** agent memory (`memory: read` / `read_write`), more than
one tool call per turn, and streaming.

## Dry runs

`ael run --dry-run` binds every capability to an implementation that returns
a sample of its declared output type. Samples are:

- `"sample"` for text, `"sample.txt"` for paths, `0` for whole numbers, `1.0` for floats and `true` for booleans;
- one item per list, or as many items as a list argument has;
- every field of a record.

Missing required inputs are sampled too. Arguments are not checked against
grants, because the values are samples. In exchange, any implementation that is
not synthesized is refused, so a dry run touches nothing and calls no model. It
shows that data flows end to end through steps, loops, branches and
verifications. The eval set uses it to check drafted workflows.

## Persistence

`ael run` stores every run unless given `--no-store`. The store is
`--store URL`, else `$AEL_STORE`, else `sqlite:///.ael/runs.sqlite3` in the
current directory.

| URL | Store |
|---|---|
| `runs.sqlite3`, `sqlite:///rel/path`, `sqlite:////abs/path` | SQLite (standard library; WAL mode) |
| `postgresql://user:pw@host/db` (optionally `#schema=name`, default `ael`) | Postgres; needs `pip install 'ael[postgres]'` (psycopg 3) |

Both use one schema:

| Table | Holds |
|---|---|
| `runs` | id, workflow, status, mode, parent run, number of executions, **the IR**, its sha256, inputs, outputs, error, working directory, policy file |
| `nodes` | one checkpoint per node path: state, call, effect, idempotent, attempts, **arguments hash**, timing, error, result, execution |
| `events` | every event of every execution, in order |
| `approvals` | one request per node: capability, effect, shown arguments and their hash, reason, status (`pending` / `approved` / `denied`), who decided and when |

Writes happen as things happen. A node is checkpointed when it starts, before
every attempt (so `attempts > 0` records that its effect may have begun), and
when it finishes. If the store cannot be written, the run fails with
`PersistenceError`.

### Resume

`ael resume RUN` continues a run that `failed`, was `cancelled` or is
`waiting`. A run still marked `running` (its process died) needs `--force`;
two processes must never execute the same run.

Resume re-executes **the IR stored with the run**, not the current source
file, with the stored inputs and working directory, under the same run id.
The policy is `--policy`, else the `ael.toml` in the run's working directory,
else deny-all. Mocks are not stored: pass `--mock` again if the run used them.

The workflow is evaluated again from the top, deterministically. For each step:

1. Its arguments are evaluated and hashed (SHA-256 of canonical JSON).
2. If its checkpoint `SUCCEEDED` with the same hash, the stored result is used.
   Nothing is called, approved or verified again.
3. Otherwise the step executes, except that a capability step whose effect is
   not `read` and that is not `idempotent` needs approval first when its
   checkpoint shows that
   - it was interrupted (`RUNNING`, `CANCELLED` or waiting, with attempts > 0):
     the effect may already have happened; or
   - it `SUCCEEDED` with different arguments: it would happen a second time.

   This holds even when the policy needs no approval for that effect.
4. Steps that `FAILED` execute again. Idempotent and read-only steps are simply
   repeated.

`let`, `if` conditions and loop lists are recomputed. A standalone `verify`
node is restored like a step, keyed on the arguments of its checks and the
values of its plain expectations. A sub-workflow step that succeeded is
restored whole; one that did not is entered, and its inner steps are restored
one by one.

### Approvals that wait

When a step needs approval, the runtime uses, in order:

1. a decision already in the store for this node **and these exact
   arguments** (a request for different arguments resets it to pending);
2. the interactive approver (a terminal prompt, or `--yes`); its answer is
   stored;
3. with a store and nobody to ask: the request is stored and the run
   **pauses**. Nothing new starts, steps already running finish, and the run
   ends with status `waiting` (exit code 3).

```bash
ael run cleanup.ael -i target=trash/x.txt     # exit 3: waiting for approval of removed
ael inspect 117e5e                             # nodes, the pending request and its arguments
ael approve 117e5e removed                     # or --deny, or --all
ael resume 117e5e                              # `before` comes from its checkpoint; `removed` runs
```

Without a store, an approval nobody answers is denied, as in v0.1.

### Replay

`ael replay RUN` runs a finished (`succeeded` or `failed`) run again under a
new run id, with mode `replay` and the original as parent, taking **every**
step and verify result from the checkpoints. It never calls a capability, so
it has no side effects and needs no policy. It reports whether the status,
the outputs and the error type and node match the recording.

A node without a matching checkpoint fails with `ReplayDiverged`. That happens
if the recording is incomplete, or if the workflow is not deterministic over
its recorded results. In a replay of a failed run, nodes that never finished
in the recording wait until the recorded failure is reproduced and cancels
them. If the run goes quiet without that, they diverge.

### Inspecting

`ael runs` lists runs, newest first, with pending approvals counted.
`ael inspect RUN [--events] [--json]` shows one run. A unique prefix of at
least 4 characters is enough wherever a run id is expected.
