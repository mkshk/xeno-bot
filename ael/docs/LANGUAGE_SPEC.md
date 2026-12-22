# AEL language specification (draft)

> The **syntax** in this document is implemented: `ael check` accepts it and
> rejects everything else. The **meaning** of programs (types, name resolution,
> evaluation order and permissions) is the design for PRs 2–5 and is not enforced
> yet. Sections marked *(planned)* describe behaviour that does not exist yet.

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
schema Invoice { vendor: String  total: Float  currency: String = "USD" }
```

## Types

`String Int Float Bool Path Duration Any Null`, plus `List<T>`, `Map<K, V>`, schema
names and `T?` (optional). Capability signatures use the same syntax.
*(planned: checking, PR 2.)*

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

`let name[: Type] = expr` binds a pure value. Builtins are pure functions.
*(planned: builtin set, PR 2.)*

### if / else

```ael
if data.total > input.threshold { ... } else if ... { ... } else { ... }
```

*(planned)* A step defined inside a branch has type `T?` outside it.

### for each

```ael
for each file in files limit 100 parallel 4 { step text { use document.extract_text path: file.path } }
```

`limit N` caps the iterations. `parallel` with no number defaults to 4.
*(planned)* A step inside the loop is a `List<T>` outside it. There is no `while` and
no recursion.

### parallel

```ael
parallel { step a { ... } step b { ... } }
```

*(planned)* Effectful steps inside a `parallel` block may run concurrently.
Elsewhere they keep source order.

### verify

```ael
verify consistent { expect len(digests) == 2 }
```

A standalone verification node. *(planned)* If it fails, the workflow fails.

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
  memory: read                    // none | read | read_write
  permissions: read_only
  // or, for a deterministic agent: workflow: some_workflow
}
```

*(planned: PR 9)* An agent is invoked with `use agent.reviewer`, and a sub-workflow
with `use workflow.name`.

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
