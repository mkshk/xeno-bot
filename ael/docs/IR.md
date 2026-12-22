# AEL IR (`ael-ir/1`)

The IR is what the compiler produces and what the runtime consumes. It is plain
JSON, self-contained and deterministic: compiling the same source with the same
manifests gives byte-identical output.

> Status: lowering, validation, `ael compile / ir / plan / visualize` are
> implemented. The runtime that executes IR arrives in PR 4. The runtime will
> refuse any document whose `version` it does not know.

```bash
ael compile examples/summarize_documents.ael -o summarize.json
ael plan summarize.json            # or the .ael file directly
ael visualize summarize.json > summarize.mmd
```

## Document

```jsonc
{
  "version": "ael-ir/1",
  "compiler": "ael 0.0.3",
  "source": {"file": "examples/x.ael", "sha256": "…"},
  "workflows": { "<name>": Workflow },
  "agents":    { "<name>": Agent },            // module-level agents
  "schemas":   ["Invoice"],                   // names of schema types (defined in "types")
  "types":     { "File": {"fields": {"path": "Path", "size": "Int"}},
                 "Invoice": {"fields": {…}, "defaults": {"currency": {"lit": "USD"}},   // schemas only, optional
                             "descriptions": {"total": "amount due"}} },
  "capabilities": { "filesystem.scan@1.0.0": Contract }   // every contract used, pinned
}
```

## Workflow

```jsonc
{
  "name": "summarize_documents",
  "description": "…",
  "inputs": { "pattern": {"type": "String", "required": false, "default": {"lit": "*.txt"}} },
  "config": { "model": {"lit": "local.reasoning"} },
  "permissions": null | {"preset": "read_only"} | {"grants": {"filesystem.read": [Expr, …]}},
  "effect": "write",                                   // strongest effect of any node
  "requirements": [{"scope": "filesystem.read", "effect": "read"}, …],
  "graph": Graph,
  "outputs": { "report": {"type": "Path", "expr": Expr} },
  "agents": { … },                                     // agents declared inside the workflow
  "span": [line, col]
}
```

## Agent

```jsonc
{
  "name": "librarian",
  "model": "local.default",                  // a model role; null for a deterministic agent
  "objective": Expr | null, "context": Expr | null, "instructions": Expr | null,   // over `input`
  "tools": ["filesystem.read@1.0.0"],          // pinned in "capabilities"
  "tool_types": { "filesystem.read@1.0.0": {"input": {"path": "Path", …}, "output": {"record": "FileContent"}} },
  "workflow": null | "name",                   // deterministic agent: the workflow it runs
  "inputs": { "question": {"type": "String", "required": true} },
  "output": "String" | Type,
  "max_iterations": 3, "timeout_ms": null | 120000,
  "budget": {"model_calls": 5, "tokens": 20000, "tool_calls": 10},   // any subset
  "memory": "none",
  "permissions": null | {"preset": …} | {"grants": …}
}
```

`tool_types` holds each tool's argument and result types in IR form. The
runtime builds the model's argument schemas from it and checks every call the
model asks for against it. Records it names are in `types`.

## Graphs and nodes

A graph is `{"nodes": [Node, …]}` in source order. Every node has:

| Field | Meaning |
|---|---|
| `id` | A step, let or verify name, or a generated region id such as `for#1`. A `#` never occurs in user names. |
| `kind` | `step`, `let`, `verify`, `if`, `foreach` or `parallel`. |
| `deps` | `[{"node": id, "kind": "data" \| "completion" \| "order"}]`. Each one points to an **earlier node of the same graph**. |
| `effect` | `read`, `write`, `external` or `irreversible`. For regions, the strongest effect inside. |
| `span` | `[line, col]` in the source, for run-time error messages. |

### Kind-specific fields

**step**

| Field | Meaning |
|---|---|
| `call` | `{"type": "capability", "ref", "name", "version"}`, `{"type": "workflow", "name"}` or `{"type": "agent", "name"}`. |
| `args` | The arguments as expressions. Defaults from the contract are filled in, so they are pinned too. |
| `idempotent` | From the contract. |
| `requirements` | `[{"scope", "effect", "target"}]`. `target` names the argument that holds the resource. |
| `resources` | Shared resources the call occupies, for example `gpu`. |
| `timeout_ms` | The step's timeout, or the contract's default. |
| `retry` | `{"attempts", "backoff", "delay_ms", "max_delay_ms", "on"}`. |
| `on_failure` | `fail` or `continue`. |
| `verify` | The step's verification clauses (see below). |
| `result_type` | The type of the result. |
| `description` | Optional text from the source. |

**let**: `expr` and `type`.

**verify**: `clauses`.

**if**: `condition`, plus the graphs `then` and `else`.

**foreach**: `var`, `iterable`, `limit` (or null), `parallel` (the concurrency) and the graph `body`.

**parallel**: the graph `body`.

**Verification clauses** take two forms:

- `{"expect": Expr, "message": Expr | null}`.
- `{"check": {"ref", "name", "version"}, "args", "expect", "timeout_ms", "requirements"}`. Inside a check's `expect`, the name `result` is bound to the check's output.

### Dependencies

- **data**: the node reads the other node's result. If that node was skipped (a branch that was not taken), or failed with `on_failure: continue`, the value is `null`. The type checker has already made sure such values are handled as optional.
- **completion**: the node inspects the other node's outcome (`failed(x)`, `error(x)`).
- **order**: the node starts only after the other node finished. This comes from an explicit `after:` or from an effect hazard.

**Regions.** A reference to anything inside a region becomes a dependency on the
region node. A region node depends on everything its contents need from outside.
Each graph can therefore be scheduled on its own.

**Effect hazards.** Outside `parallel` blocks, nodes are ordered when they touch
the same *resource family* (the first part of a permission scope, for example
`filesystem`) and one of them has a side effect:

- A write waits for earlier reads and writes of that family.
- Later reads wait for the write.

Read-only nodes otherwise run as soon as their data is ready. Nodes that need no
scope, such as `data.hash`, are never held back. Inside `parallel { }` the
author asserts independence, so no hazard edges are added. The iterations of a
`for each` run `parallel` at a time; the default is 1, which runs them in order.

## Expressions

| JSON | Meaning |
|---|---|
| `{"lit": v}` | A literal. Durations are integer milliseconds. |
| `{"ref": "name"}` | An input or config record, a node result or a loop variable. |
| `{"get": E, "field": "f"}` | Field access. `"project": true` means E is a list and the field is taken from each item. A null base gives null. |
| `{"index": E, "at": E}` | Indexing. |
| `{"call": "len", "args": […]}` | A builtin (see `ael builtins`). |
| `{"failed": "step"}`, `{"error": "step"}` | Outcome inspection. |
| `{"op": "+", "args": [L, R]}` | A binary operator. Unary operators are `"not"` and `"neg"`. |
| `{"list": […]}`, `{"map": {"k": E}}` | List and map literals. |
| `{"concat": [E, …]}` | An interpolated string. |
| `{"schema": "Invoice"}` | A schema argument, as used by `data.extract`. |

## Types

Types are written as follows:

- primitives as strings: `"String"`, `"Int"`, `"Float"`, `"Bool"`, `"Path"`, `"Duration"`, `"Any"`, `"Null"`, `"Schema"`;
- `{"list": T}`, `{"map": [K, V]}` and `{"optional": T}`;
- named records as `{"record": "File"}`, defined in `types`;
- anonymous records as `{"fields": {…}}`.

An entry for a declared schema may also carry `defaults`, which maps a field to
an expression evaluated with an empty scope, and `descriptions`, which maps a
field to text. A runtime that ignores them still runs the document. A schema
argument evaluates to `{"name", "fields", "defaults", "descriptions", "types"}`,
where `types` holds the records the schema refers to.

## Validation

`ael.ir.validate(doc)` checks:

- the version;
- unique node ids per workflow;
- known node and dependency kinds;
- that every dependency points to an earlier node of the same graph, which also rules out cycles;
- that every capability a step calls is pinned in `capabilities`.

`ael plan` and `ael visualize` validate any `.json` document before using it.
