# AEL language specification (draft)

> Implemented: the syntax, name resolution, types, capability contracts and
> static permission checks (`ael check`), plus execution (`ael run`, see
> RUNTIME_SPEC.md). Sections marked *(planned)* name the PR that adds them.

## Lexical structure

- **Comments:** `// line`, `# line`, `/* block */`.
- **Whitespace and newlines** are insignificant. Commas and semicolons between items are optional.
- **Identifiers:** `[A-Za-z_][A-Za-z0-9_]*`.
- **Reserved words:** `workflow step agent schema let if else for each in parallel verify expect check use true false null and or not`.
- **Contextual words** stay identifiers: `input output config permissions description limit retry timeout after on_failure`. So `input.directory` works, and so does an argument named `timeout`.
- **Numbers:** `42`, `1_000`, `2.5`.
- **Durations:** a number with a unit glued on: `250ms 30s 5m 2h 1d`.
- **Strings:** `"..."` with the escapes `\n \t \r \" \\ \$ \0 \uXXXX` and interpolation `${expr}`.
- **Triple-quoted strings:** `"""..."""` can span lines. They lose one leading newline, their common indentation and trailing whitespace, and they can also interpolate.
- **Operators:** `+ - * / % == != < > <= >= and or not in`. Comparisons cannot be chained (`a < b < c` is error E0120).

## Module

A file holds any number of `workflow`, `schema` and `agent` declarations.

```ael
schema Invoice {
  vendor: String "the company that issued the invoice"
  total: Float "amount due, in the invoice currency"
  currency: String = "USD"
}
```

A field is `name: Type`, optionally `= default`, optionally followed by a
plain string that describes it. Descriptions and defaults are kept in the IR;
`data.extract` shows them to the model, and fills in defaults for fields the
model leaves out.

## Types

`String Int Float Bool Path Duration Any Null Schema`, plus `List<T>`, `Map<K, V>`,
record types (schemas, and the types manifests declare, such as `File`), and `T?`
(optional). Capability signatures use the same syntax.

Assignability rules:

- `Int` can be used where `Float` is expected.
- `String` and `Path` can be used for each other.
- `Null` can be used for any `T?`.
- `T` can be used for `T?`, but `T?` **cannot** be used for `T` (E0214, with the hint "use default(x, fallback)").
- `List` is covariant.
- Records are **structural**: a record fits where another is expected if it has every non-optional field of the target, with assignable types.
- `Any` turns checking off.
- A map literal `{ a: 1 }` is an anonymous record.

Field access on a list of records **projects**: if `docs` is `List<Document>`, then
`docs.content` is `List<String>`. Field access on `T?` gives an optional result.

## Names and scopes

- `input` is a record of the workflow's inputs, and `config` is a record of its config values.
- A step binds its name to its result. A `let` binds a value. `verify name { }` binds a `Bool`.
- Names are bound **top to bottom**. Using a name before its definition is E0205, and the hint gives the line where it is defined.
- Names are unique in a workflow, including across `if` / `else` branches (E0204). `input`, `config` and `result` are reserved (E0220).
- Outside the region that defines it:
  - a step inside `if` or `else` has type `T?`;
  - a step inside `for each` has type `List<T>`;
  - a step with `on_failure: continue` has type `T?` everywhere.
- Statements in the same `parallel` block cannot refer to each other (E0206).
- A step cannot use its own result in its arguments (E0229). Inside its own `verify` block, its name is its (successful) result.
- Workflows cannot call themselves, directly or through other workflows or agents (E0211).

## Workflow

```ael
workflow name {
  description: "..."
  input  { directory: Path  pattern: String = "*.txt" }
  config { model: "local.reasoning" }
  permissions { filesystem.read: [input.directory] }   // or: permissions: read_only
  ...statements...
  output { report = saved.path  count: Int = len(files) }
}
```

## Statements

### step

A step calls one capability. **Its name is its result.**

```ael
step files {
  use filesystem.scan@1          // required; @N pins a major version
  path: input.directory          // arguments: name: expression
  retry { attempts: 3, backoff: exponential, delay: 1s, max_delay: 1m, on: [error, timeout] }
  timeout: 30s
  after: [cleanup]               // extra ordering edge
  on_failure: continue           // or fail (default)
  description: "..."
  verify {
    expect len(files) > 0, "no files under ${input.directory}"
    check filesystem.exists { path: input.directory } expect result == true
  }
}
```

The short form `retry: 3` means `retry { attempts: 3 }`. A reserved word can be an
argument name when a `:` follows it (`schema: Invoice`).

### let

`let name[: Type] = expr` binds a pure value.

### Builtins

Builtins are pure functions, with no I/O, no clock and no randomness. `ael builtins` lists them:

- **Lists and maps:** `len`, `join`, `sort`, `unique`, `flatten`, `first`, `last`, `min`, `max`, `sum`, `keys`, `values`, `range`.
- **Text:** `split`, `lower`, `upper`, `trim`, `replace`, `starts_with`, `ends_with`.
- **Conversion and numbers:** `str`, `int`, `float`, `round`, `abs`.
- **Optional values:** `default`, `present`.
- **Paths:** `basename`, `dirname`, `extension`, `join_path`.

`failed(step)` and `error(step)` are special forms. They work only on a step
declared with `on_failure: continue` (E0210) and return `Bool` and `Error?`.
`Error` is `{type, message, step, attempt}`.

### if / else

```ael
if data.total > input.threshold { ... } else if ... { ... } else { ... }
```

The condition must be `Bool` (E0237). A step defined inside a branch has type `T?` outside it.

### for each

```ael
for each file in files limit 100 parallel 4 { step text { use document.extract_text path: file.path } }
```

`limit N` caps the iterations. `parallel` with no number defaults to 4. The
iterable must be a `List` (E0219). A step inside the loop is a `List<T>` outside it.
There is no `while` and no recursion.

### parallel

```ael
parallel { step a { ... } step b { ... } }
```

Statements in the block cannot refer to each other, and they are independent, so
they may run concurrently even when they have effects.

### Evaluation order

The compiler decides the order (see IR.md); the runtime (PR 4) follows it.

- A node runs once the nodes it reads are done.
- Outside `parallel`, two nodes that touch the same resource family (for example
  `filesystem`) keep their source order if either has a side effect.
- `after: [x]` adds an explicit edge.
- Pure capabilities and `let` bindings are never held back.

### verify

```ael
verify consistent { expect len(digests) == 2 }
```

A standalone verification node. Each `expect` must be `Bool`. A `check` must use a
read-only capability (E0217), and inside its `expect`, `result` is that capability's
output. If verification fails, the workflow fails.

## Agents

```ael
agent reviewer {
  model: local.reasoning
  objective: "Review ${input.doc}"
  instructions: """
    Be brief.
  """
  tools: [filesystem.read, document.extract_text@1]
  input { doc: Path }
  output: Report
  max_iterations: 5
  timeout: 2m
  budget { tokens: 20000, tool_calls: 10 }
  memory: none                    // none (read | read_write: planned)
  permissions: read_only
  // or, for a deterministic agent: workflow: some_workflow
}
```

An agent is invoked with `use agent.reviewer`, and a sub-workflow with
`use workflow.name`. The arguments are checked against their `input` blocks.

- **The result type** is the agent's `output` (default `String`), or the workflow's outputs as a record.
- **Effects and scopes:** an agent needs the scopes of its tools, plus those of the workflow it delegates to. A sub-workflow needs the scopes of its own steps. The caller's permissions must grant all of them (E0304, E0306).
- **Agent checks:**
  - it needs an `objective` or a `workflow` (E0231), and an objective needs a `model` (E0239);
  - `max_iterations` must be between 1 and 50 (E0232);
  - the budget keys are `tokens`, `tool_calls` and `model_calls` (E0233);
  - `memory` is `none`, `read` or `read_write` (E0241);
  - an agent's own permissions must cover its tools.
- **Running a deterministic agent** (`workflow:`) runs its workflow with the caller's permissions narrowed by the agent's.
- **Running a model-backed agent** (`objective:`) is a loop of model turns: each turn the model calls one of the agent's `tools` or finishes with a result of the `output` type. See RUNTIME_SPEC.md, "Agents".
  - `model` names a model role in the policy: `local.reasoning` and `reasoning` both mean the role `reasoning`.
  - `max_iterations` is the number of model turns (default 3). The last turn can only finish.
  - `objective`, `context` and `instructions` are expressions over `input`; `instructions` can be a list of strings.
  - `timeout` limits the whole agent.
  - *(planned)* `memory: read` and `read_write`. Today an agent with memory other than `none` fails when it runs (`ImplementationMissing`).

## Permissions (static checks)

`permissions { scope: [resources...] }` grants scopes. A step needs every scope its
capability declares (see CAPABILITIES.md).

- A missing scope is E0304. A workflow with no permissions block that uses a scoped capability is E0305.
- `permissions: read_only` allows only `read` effects, and `permissions: none` allows no scoped capability (E0306).
- Unknown scopes are E0302, and entries must be lists of strings or paths (E0308).

At run time, the grants are narrowed to the trusted policy, and the actual
resource values are checked before every call (see SECURITY.md). A grant the
policy does not cover simply has no effect.

## Expressions

The forms are literals, names, `a.b`, `a[i]`, calls `f(x, y)`, lists `[...]`, maps
`{ key: v, "quoted key": v }`, interpolated strings and durations.

Precedence, from loosest to tightest:

1. `or`
2. `and`
3. `not`
4. comparisons and `in`
5. `+ -`
6. `* / %`
7. unary `-`
8. postfix

## Error codes (parser)

| Code | Meaning |
|---|---|
| E0001–E0006 | lexer: bad character, unterminated string or comment, bad duration unit, bad escape, bad interpolation |
| E0101 | expected token not found |
| E0102 | reserved word used as a name |
| E0103 | missing closing brace or bracket |
| E0104 | something other than workflow, schema or agent at top level |
| E0105 | unknown agent property |
| E0106 | bad capability reference |
| E0107 | `key: value` where a statement is expected |
| E0108 | expected a statement |
| E0109 | more than one `use` in a step |
| E0110 | duplicate argument |
| E0111 | bad `on_failure` |
| E0112 | step without `use` |
| E0113 | bad retry option |
| E0114 | malformed `for each` |
| E0115 | bad verify clause |
| E0116 | interpolation where a plain string is required |
| E0117 | string required |
| E0118 | whole number required |
| E0119 | duration required |
| E0120 | chained comparison |
| E0121 | bad field access |
| E0122 | keyword cannot start an expression |
| E0123 | expected a value |
| E0124 | bad map key |
| E0125 | junk after an expression inside `${}` |
| E0126 | junk after a type |
| E0127 | statement keyword inside a step |

## Error codes (checker)

| Code | Meaning |
|---|---|
| E0201 | unknown type, or wrong number of type arguments |
| E0202 | type or schema defined twice |
| E0203 | workflow or agent defined twice |
| E0204 | name defined twice, or a loop variable that hides a name |
| E0205 | unknown name, or a name used before its definition |
| E0206 | reference between statements of one `parallel` block |
| E0207 | no such field |
| E0209 | a value that may be null used where it cannot be |
| E0210 | misuse of `failed()` / `error()` |
| E0211 | recursion between workflows |
| E0212 | unknown argument, or a non-step in `after:` |
| E0213 | missing required argument |
| E0214 | type mismatch |
| E0215 | bad retry count or timeout |
| E0217 | `check` with a capability that is not read-only |
| E0218 | a `Schema` argument that is not a schema |
| E0219 | `for each` over a non-list |
| E0220 | reserved name |
| E0222 | an operator applied to the wrong types |
| E0223 | indexing a value that cannot be indexed |
| E0224 | unknown function |
| E0225 | wrong number of arguments |
| E0226 | builtin argument types |
| E0227 | `not` or unary `-` on the wrong type |
| E0228 | duplicate key in a map literal |
| E0229 | a step that uses its own result |
| E0230 | agent delegates to an unknown workflow |
| E0231 | agent has neither objective nor workflow |
| E0232 | bad `max_iterations` |
| E0233 | unknown budget key |
| E0234 | output type mismatch |
| E0235 | output declared twice |
| E0236 | input, field or config key declared twice |
| E0237 | condition is not `Bool` |
| E0238 | bad loop limit or parallelism |
| E0239 | agent has an objective but no model |
| E0240 | capability reference used as a value |
| E0241 | unknown agent memory mode |
| E0301 | unknown capability, workflow or agent |
| E0302 | unknown permission scope |
| E0303 | unknown permission preset |
| E0304 | scope not granted |
| E0305 | no permissions block, but a scope is needed |
| E0306 | forbidden by `read_only` / `none` |
| E0308 | a malformed permission entry |
| E0309 | no version matches the pin |
| E0310 | permission scope given twice |
| E0311 | version pin on a workflow or agent |
| W0201 | retrying a non-idempotent effect |
| W0202 | unused result of a read-only step |
| W0203 | comparison that is always false or always true |
