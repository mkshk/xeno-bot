# The planner

`ael draft "TASK"` has a local model write an AEL workflow for a task in plain
language. AEL checks the draft and sends the errors back until it compiles. The
result is source text, checked like anything else and never run by the
planner.

> Implemented in PR 8: `ael draft`, the repair loop, the JSON-outline
> fallback, `ael eval` with a built-in task set, and `ael run --dry-run`.

```bash
ael draft "Summarize every text document in a folder and write one markdown report" -o summarize.ael
ael plan summarize.ael                      # what it would do: stages, effects, permissions
ael run summarize.ael --dry-run             # on synthesized results: touches nothing
ael run summarize.ael -i directory=data/docs
```

A draft needs a `[models]` section in `ael.toml` (see MODELS.md). It uses the
role `planner` if there is one, otherwise `default`, or `--role`.

## How a draft is made

1. **Source.** The model gets a compact language reference with a worked
   example, the permission scopes, the capability catalog (generated from the
   registry, with exact argument names and types), and the builtins. That is
   about 2,200 tokens (PR 10 and 11 added `code.python`, `web.fetch` and
   `browser.fetch` to the catalog), so it fits small contexts. Tools of MCP
   servers the policy configures, once synced, are in the catalog too, so a
   draft can use them. The model replies with one
   AEL file.
2. **Check and repair.** The file is parsed and checked. If there are errors,
   the model gets each one back with its code, message, the line it is on and
   the compiler's hint, and is asked for the whole corrected file. This
   repeats up to `--repairs` times (default 2). Only the last attempt is sent
   back, so the context stays small.
3. **Outline fallback.** If the source still does not compile, the model is
   asked for a JSON outline of the workflow instead, under a JSON Schema the
   server enforces. Ollama enforces JSON Schemas but ignores GBNF grammars (see
   ROADMAP.md, "Research"). AEL renders the outline to source, so braces,
   keywords and statement order are always right. Values that are not
   expressions over names the outline defines (`out/report.md`, `*.txt`, a
   prompt) are quoted as strings. The rendered source is checked, with the
   same number of repairs.

A draft is accepted only when it has no errors, contains a workflow, and that
workflow has at least one statement. Warnings are shown but do not block it.

Decoding is greedy, and each round uses a different fixed seed. Reasoning is
off unless `--think` is given.

## What the compiler adds

The repair loop is only as good as the diagnostics. The eval set showed which
mistakes small models make, and the checker now has hints for them:

| Mistake | Hint |
|---|---|
| `[for f in files]` (a comprehension) | there are none; `files.path` already projects over the list |
| `permissions { llm.embed: [...] }` | a capability, not a scope; it needs no permission (or names the scope it needs) |
| `folder` for an input | write `input.folder` |
| `exists.result` on a Bool | it is a Bool itself: use it directly |
| `schema: "Invoice"` | the name without quotes, and declare the schema |
| `file.content` on a File | read it with document.extract_text or filesystem.read |

## The eval set

`ael eval` drafts every task in `src/ael/planner/eval_tasks.json` and scores it.
A task passes when all of these hold:

- the draft compiles;
- it uses the capabilities the task needs (`a|b` accepts either);
- it uses none of the forbidden ones;
- it runs end to end in a dry run.

`--only ID,ID` runs some tasks, `--tasks FILE` runs another set, and
`-o report.json` keeps every attempt with its source and errors.

### Results

Measured on 2026-12-22 with `qwen3.5:9b-q4_K_M` on Ollama (RTX 3070, 8 GB, `num_ctx` 8192), 2 repairs per mode.
The first run used the planner as first written. The second ran after the hints above were added to the
checker and the matching rules to the reference.

| Run | Passed | Details |
|---|---|---|
| before the hints | 6/12 | compiled 7/12, first try 2, via outline 7, mean attempts 3.92, 9 min |
| after | 7/12 | compiled 10/12, first try 2, via outline 8, mean attempts 3.83, 13 min |

| Task | Before the hints | After |
|---|---|---|
| count_files | pass (1 attempt) | pass (1 attempt) |
| summarize_folder | pass (2 attempts) | fail (6 attempts, outline) |
| invoice_triage | fail (6 attempts, outline) | fail (4 attempts, outline) |
| same_content | fail (6 attempts, outline) | pass (4 attempts, outline) |
| classify_tickets | fail (6 attempts, outline) | pass (5 attempts, outline) |
| answer_question | fail (6 attempts, outline) | fail (6 attempts, outline) |
| config_name | fail (4 attempts, outline) | fail (5 attempts, outline) |
| backup_file | fail (6 attempts, outline) | fail (3 attempts) |
| size_report | pass (1 attempt) | pass (2 attempts) |
| tolerant_extract | pass (2 attempts) | pass (1 attempt) |
| translate_file | pass (4 attempts, outline) | pass (4 attempts, outline) |
| title_markdown | pass (3 attempts) | pass (5 attempts, outline) |

What the numbers say:

- The **outline fallback does most of the work** for this model. Free-form source rarely compiles on the first try (2 of 12), and repairs of free-form source help less than switching to the outline.
- **Better hints raised the compile rate** from 7 to 10 of 12, but the pass rate only moved from 6 to 7. Most remaining failures are drafts that compile but do not do the job: `config_name` parses the path instead of the file's content, and `invoice_triage` lost its steps in the outline. The capability check catches both.
- **Results vary between runs.** Each prompt change alters the greedy decode. `summarize_folder` passed in the first run and failed in the second. With 12 tasks, a difference of one task is noise.
- One failure in the second run (`config_name`'s dry run) came from the dry-run sample for `Any`, which was then changed from a string to a map.

## Limits

- The planner writes single workflows. It does not write agents or multi-workflow files on purpose. The outline subset has no `parallel` or standalone `verify` (a step can still have `expect`s).
- "Compiles and runs on samples" is not "does what was asked". Read the draft, and use `ael plan` and a dry run, before running it for real. The policy and approvals apply as to any workflow.
- The eval set is small. It measures one model on the machine it runs on; numbers for other models will differ.
