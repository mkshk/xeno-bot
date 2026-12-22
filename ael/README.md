# AEL: Agent Execution Language

AEL is a small, local-first language for agent workflows. You (or a local LLM)
write a `.ael` file. AEL validates it against a capability manifest, compiles it
to a versioned graph and runs it deterministically. Effects are permission-checked
and verified, and nothing runs that did not pass validation.

## Status

This is an early release. **Only the front end exists:**

- the lexer, parser, typed AST and diagnostics;
- `ael check`, which checks syntax only;
- `ael ast`.

Type checking, capabilities, the IR, the runtime, persistence, the planner and
agents are designed but **not implemented**. See [docs/ROADMAP.md](docs/ROADMAP.md)
for the PR-by-PR plan and the research behind it.

## Try it

```bash
cd ael
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
ael check examples/summarize_documents.ael
ael check examples/triage_invoices.ael --json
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
  step saved { use filesystem.write  path: input.report  content: join(text, "\n\n") }

  output { report = saved.path }
}
```

## Docs

- [ROADMAP.md](docs/ROADMAP.md): the plan, the research and what is done.
- [ARCHITECTURE.md](docs/ARCHITECTURE.md): stages, diagnostics, and the planned IR, runtime and security model.
- [LANGUAGE_SPEC.md](docs/LANGUAGE_SPEC.md): syntax (implemented) and semantics (planned).
