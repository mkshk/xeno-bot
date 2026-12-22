# AEL: Agent Execution Language

AEL is a small, local-first language for agent workflows. You (or a local LLM)
write a `.ael` file. AEL validates it against a capability manifest, compiles it
to a versioned graph and runs it deterministically. Effects are permission-checked
and verified, and nothing runs that did not pass validation.

## Status

This is v0.7, an early release. What exists:

- the lexer, parser, typed AST and diagnostics;
- the type system;
- capability contracts in JSON manifests, and the registry that loads them;
- a semantic checker covering names, types, arguments and static permissions;
- lowering to a versioned JSON IR, with an execution plan and a Mermaid view;
- a runtime with retries, timeouts, verification, branches, bounded loops,
  parallelism and fail-fast cancellation;
- persistence: every run is stored (SQLite by default, Postgres optionally)
  with per-step checkpoints, so a failed or interrupted run can be resumed,
  approvals can wait, and a finished run can be replayed without side effects;
- local models through capabilities (`llm.generate`, `llm.classify`,
  `llm.embed`, `data.extract`, `vector.rank`), served by Ollama or an
  OpenAI-compatible local server. Models are mapped to roles by the policy, and
  only local or private servers are used by default. See
  [MODELS.md](docs/MODELS.md);
- a planner: `ael draft "task"` has a local model write the workflow, checks
  it and feeds the errors back until it compiles, with a schema-constrained
  JSON fallback. `ael eval` measures it on a built-in task set, and
  `ael run --dry-run` runs a draft on synthesized results. See
  [PLANNER.md](docs/PLANNER.md);
- agents: a local model works toward an objective with a fixed set of tools.
  Every tool call is checked and recorded like a step, within budgets for turns,
  tool calls and tokens. An agent can pause for approval and resume. See
  [RUNTIME_SPEC.md](docs/RUNTIME_SPEC.md#agents);
- `code.python`: Python in a fresh Docker container with no network, no host
  files and resource limits, never on the host; and `web.fetch`, which obeys
  robots.txt, spaces out requests and refuses private addresses. See
  [SECURITY.md](docs/SECURITY.md#the-code-sandbox);
- MCP servers: `ael mcp sync` turns their tools into checked capabilities,
  with effects you decide and schemas pinned against drift. See
  [MCP.md](docs/MCP.md);
- `ael watch DIR FILE`, which runs a workflow for each new or changed file, and
  an optional headless browser (`browser.fetch`) that applies the web rules to
  every request a page makes.

The commands are `ael check`, `ael ast`, `ael capabilities list|describe`,
`ael builtins`, `ael compile`, `ael ir`, `ael plan`, `ael visualize`, `ael run`,
`ael policy`, `ael models`, `ael draft`, `ael eval`, `ael runs`, `ael inspect`, `ael approve`, `ael resume`,
`ael replay`, `ael mcp` and `ael watch`.

Real filesystem and document capabilities run under a trusted policy file
(`ael.toml`), which permissions can only narrow. Actual paths are checked before
every call, and irreversible effects need approval. See
[SECURITY.md](docs/SECURITY.md).

**Not implemented yet:**

- agent memory (`memory: read` / `read_write`);
- MCP over HTTP, and MCP resources and prompts.

See [docs/ROADMAP.md](docs/ROADMAP.md) for the PR-by-PR plan and the research
behind it.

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
cd examples   # has ael.toml: read data/, write out/
ael run summarize_documents.ael -i directory=data/docs     # writes out/report.md
ael run compare_sources.ael -i left=data/compare/left.txt -i right=data/compare/right.txt
ael run triage_invoices.ael -i invoice=data/invoices/acme-2026-11.txt --mock mocks/data_extract.json
ael run ask_documents.ael -i question="What is local-first?" --mock mocks/ask_documents.json
ael models --check            # after adding [models] to ael.toml: then drop the --mock flags
ael run research_agent.ael -i question="What does local-first mean here?"   # an agent; needs [models]
ael run page_report.ael -i url=https://example.com/   # web.fetch + code.python; needs Docker
(cd mcp && ael mcp sync && ael run search_notes.ael -i word=local)   # an MCP server's tools
ael watch data/invoices triage_invoices.ael --file-input invoice --once --mock mocks/data_extract.json
ael runs                                  # stored in .ael/runs.sqlite3
ael inspect <run-id>                      # nodes, results, approvals
ael replay <run-id>                       # re-run from checkpoints, calling nothing
cd .. && ael ast examples/compare_sources.ael | head
pytest
```

A run that fails can be fixed and continued with `ael resume <run-id>`: steps
that already succeeded with the same arguments are not run again. A step that
needs approval when nobody is at a terminal pauses the run (exit code 3) until
`ael approve <run-id> <node>`.

The core needs Python 3.11+ and nothing else. For PDF text,
`pip install -e '.[pdf]'`; for a Postgres run store, `pip install -e '.[postgres]'`
and `--store postgresql://...` (or `$AEL_STORE`).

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
- [ARCHITECTURE.md](docs/ARCHITECTURE.md): stages, diagnostics, the IR, the runtime and the security model.
- [LANGUAGE_SPEC.md](docs/LANGUAGE_SPEC.md): syntax, types, scoping and error codes.
- [CAPABILITIES.md](docs/CAPABILITIES.md): the manifest format and the checks made with it.
- [IR.md](docs/IR.md): the compiled form the runtime executes.
- [MCP.md](docs/MCP.md): MCP servers' tools as capabilities.
- [RUNTIME_SPEC.md](docs/RUNTIME_SPEC.md): scheduling, states, retries, verification, errors, bindings, persistence, resume and replay.
- [SECURITY.md](docs/SECURITY.md): trust boundaries, policy, permissions and approvals.
- [MODELS.md](docs/MODELS.md): model roles, what is sent to the server, structured output, errors.
- [PLANNER.md](docs/PLANNER.md): drafting workflows with a local model, the repair loop, the fallback, the eval set.
