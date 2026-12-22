# Local models

AEL calls language models only through capabilities: `llm.generate`,
`llm.classify`, `llm.embed` and `data.extract`. A workflow names a **role**
(`role: "embed"`), never a model or a server. The trusted policy file maps
roles to models. Which model runs, and where, is therefore the operator's
decision, like permissions.

> Implemented in PR 7: roles in `ael.toml`, an Ollama client and a client for
> OpenAI-compatible local servers (llama-server, vLLM, LM Studio), the
> capabilities above, `vector.rank`, and `ael models`.
>
> PR 9 added model-backed agents, which use the same roles (see "Agents" below).
>
> Not yet: a persistent vector index. `vector.rank` ranks the vectors it is given.

## Configuration

```toml
[models]
provider = "ollama"               # or "openai": any OpenAI-compatible server
url = "http://127.0.0.1:11434"
options = { num_ctx = 8192 }      # sent with every request, as is
seed = 0                          # decoding seed; a retry adds the attempt number
timeout = "300s"                  # per request
max_input_chars = 24000           # longer input is refused, not truncated
# allow_remote = true             # needed for a server that is not local or private

[models.roles]
default = "qwen3.5:9b"
embed = { model = "qwen3-embedding:0.6b", options = {} }
extract = { model = "qwen3:8b", think = false }
```

- A role is a model name, or a table with `model` plus any of `provider`, `url`, `options`, `think`, `max_input_chars`, `timeout` and `api_key_env`. Its keys override the shared ones. A role's `options` **replace** the shared `options` rather than merging with them.
- `llm.generate`, `llm.classify` and `data.extract` use the role `default` unless the step passes `role:`. `llm.embed` uses `embed`.
- `api_key_env` names an environment variable holding a key, for a server that wants one. Keys never go in the policy or the workflow.
- `ael models` lists the roles. `ael models --check` asks each server whether it has the model. That request loads nothing.
- Without a `[models]` section, model capabilities fail with `ModelUnavailable` and nothing is called.

## What is sent

Each request carries exactly:

- the model;
- the messages;
- the role's `options`;
- `temperature`, `seed` and the token limit;
- for structured output, a JSON Schema (Ollama `format`, OpenAI `response_format`);
- `think`.

Nothing else is sent. In particular there is no `keep_alive`, and no context
size unless `options` sets one.

**Sharing a server with other apps.** Ollama reloads a model when a request
asks for a different `num_ctx` than it is loaded with, which costs the next
user a cold start. On a shared server, set the role's `options` to what the
other apps send for that model. `ael models` shows the options each role uses.

## Determinism and recording

- Decoding is greedy (`temperature` 0) with a fixed seed. A retry uses `seed + attempt - 1`, so it can produce a different answer.
- Reasoning mode (`think`) is **off** unless the step or the role turns it on. For models without a reasoning mode, the flag is dropped.
- Every result is checkpointed (see RUNTIME_SPEC.md). `ael resume` does not call the model again for a step that already succeeded with the same arguments, and `ael replay` reproduces a run without calling a model at all.
- Each call logs a `capability_log` event with the role, the model and the token counts.

## Structured output

`data.extract` turns its schema argument into a JSON Schema, which the server
enforces while decoding:

- Fields with a default, and optional fields, are not required.
- Field descriptions (`total: Float "amount due"`) are included.
- Records referenced by the schema are expanded inline.

AEL then checks the reply again. Unknown fields are dropped, defaults are
filled in, and `3.0` becomes `3` for an `Int`. A reply that still does not fit
is a retryable `ModelOutputInvalid`: it is never passed on. AEL never invents a
value for a required field.

`llm.classify` constrains the reply to its labels the same way.

## Errors

| Type | Retryable | When |
|---|---|---|
| `ModelUnavailable` | yes when the server is unreachable; no for an unknown role or no `[models]` | |
| `ModelNotFound` | no | the server does not have the model (`ollama pull NAME`) |
| `ModelError` | yes for 5xx and 429 | the server failed or returned something unusable |
| `ModelOutputInvalid` | yes when the reply is not valid JSON or does not fit; no when it was cut off by the token limit | |
| `InputTooLong` | no | input over `max_input_chars` |
| `RemoteModelRefused` | no | the server resolves to a public address and `allow_remote` is not set |

`llm.generate` returns text cut off by its token limit with `finished: false`.
If the model produced no text at all before the limit (for example, it spent
the budget reasoning), the step fails with `ModelOutputInvalid`.

## Capabilities

| Capability | Input | Output |
|---|---|---|
| `llm.generate@1` | `prompt`, `system?`, `role = "default"`, `max_tokens = 1024`, `temperature = 0.0`, `think?` | `Generation {text, model, input_tokens, output_tokens, finished}` |
| `llm.classify@1` | `text`, `labels: List<String>`, `instructions?`, `role` | `Classification {label, model}` |
| `llm.embed@1` | `texts: List<String>`, `role = "embed"` | `Embeddings {vectors: List<List<Float>>, model, dimensions}` |
| `data.extract@1` | `text`, `schema: Schema`, `instructions?`, `role`, `max_tokens = 2048` | the schema's record |
| `vector.rank@1` | `query: List<Float>`, `vectors: List<List<Float>>`, `top_k = 5`, `min_score?` | `List<Match {index, score}>`, best first; ties keep index order |

All are `read` effects. The model capabilities hold the `gpu` resource, so by
default one model call runs at a time (`[resources] gpu = 1`).

`examples/ask_documents.ael` puts them together: it embeds documents and a
question, ranks them, classifies the question and answers from the best
document.

## Agents

A model-backed agent (`agent x { model: local.default  objective: ... }`)
uses the role its `model` names: `local.default` and `default` both mean the
role `default`. Each turn is one chat request to that role, with the same
options, seed and reasoning setting as `llm.generate`, a JSON Schema in
`format` (Ollama) or `response_format` (OpenAI-compatible), and `num_predict` /
`max_tokens` 2048. Turns hold the `gpu` resource. The schema uses `anyOf` and
`const`, which Ollama and llama.cpp grammars support. How the loop works:
RUNTIME_SPEC.md, "Agents".

`examples/research_agent.ael` has an agent list a directory, read what looks
relevant, and answer with its sources. With qwen3.5:9b on Ollama
(RTX 3070) it took 3 turns and 3.9 s for a question the files answer. For
one they do not answer, it read every file and replied that the files do not
mention it, in 5 turns and 4.2 s.
