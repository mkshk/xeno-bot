# AEL: Agent Execution Language

AEL is a small, local-first language for agent workflows. You (or a local LLM)
write a `.ael` file. AEL validates it against a capability manifest, compiles it
to a versioned graph and runs it deterministically. Effects are permission-checked
and verified, and nothing runs that did not pass validation.

## Status

This is an early release. What exists:

- the lexer, parser, typed AST and diagnostics;
- the type system;
- capability contracts in JSON manifests, and the registry that loads them;
- a semantic checker covering names, types, arguments and static permissions;
- lowering to a versioned JSON IR, with an execution plan and a Mermaid view;
- a runtime with retries, timeouts, verification, branches, bounded loops,
  parallelism and fail-fast cancellation.

The commands are `ael check`, `ael ast`, `ael capabilities list|describe`,
`ael builtins`, `ael compile`, `ael ir`, `ael plan`, `ael visualize` and `ael run`.

**Not implemented yet:**

- real filesystem and document capabilities, and permission enforcement at run
  time (PR 5). Until then, workflows run against mocks, plus the pure `data.*`
  capabilities;
- persistence;
- the planner;
- model-backed agents. See [docs/ROADMAP.md](docs/ROADMAP.md)
for the PR-by-PR plan and the research behind it.

## Try it

```bash
cd ael
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
ael check examples/summarize_documents.ael
ael check examples/triage_invoices.ael --json
ael capabilities describe filesystem.scan
ael plan examples/summarize_documents.ael
ael visualize examples/compare_sources.ael
ael run examples/summarize_documents.ael -i directory=/docs --mock examples/mocks/summarize_documents.json
ael ast examples/compare_sources.ael | head
pytest
```

The core needs Python 3.11+ and nothing else.

## A taste

```ael
workflow summarize_documents {
  input { directory: Path  report: Path = "report.md" }
  permissions { filesystem.read: [input.directory]  filesystem.write: [input.report] }

  step files {
    use filesystem.scan@1
    path: input.directory
    verify { expect len(files) > 0, "nothing in ${input.directory}" }
  }
  for each file in files limit 100 {
    step text { use document.extract_text  path: file.path  retry: 3  timeout: 30s }
  }
  step saved { use filesystem.write  path: input.report  content: join(text.content, "\n\n") }

  output { report = saved.path }
}
```

## Docs

- [ROADMAP.md](docs/ROADMAP.md): the plan, the research and what is done.
- [ARCHITECTURE.md](docs/ARCHITECTURE.md): stages, diagnostics, the IR, the runtime, and the planned security model.
- [LANGUAGE_SPEC.md](docs/LANGUAGE_SPEC.md): syntax, types, scoping and error codes.
- [CAPABILITIES.md](docs/CAPABILITIES.md): the manifest format and the checks made with it.
- [IR.md](docs/IR.md): the compiled form the runtime executes.
- [RUNTIME_SPEC.md](docs/RUNTIME_SPEC.md): scheduling, states, retries, verification, errors and bindings.
