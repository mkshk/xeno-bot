# MCP servers as capabilities

AEL can use the tools of [Model Context Protocol](https://modelcontextprotocol.io/)
servers. Each tool becomes an ordinary capability, with a contract, an effect, a
permission scope, approvals and checkpoints, so a workflow that uses one is
checked like any other.

> Implemented in PR 11: stdio servers, `ael mcp sync` and `ael mcp list`, pinned
> contracts, calls, and drift detection.
>
> Not supported: the Streamable HTTP transport, resources, prompts, sampling,
> roots and elicitation. A server that asks for these gets "not supported".

## 1. Configure the server in the policy

```toml
[permissions]
"mcp.notes" = ["*"]                       # the scope every tool of the server needs

[mcp.servers.notes]
command = ["python3", "notes_server.py"]   # program and arguments; never run through a shell
env = { NOTES_DIR = "../data/docs" }       # variables for the server
env_pass = ["GITHUB_TOKEN"]                # variables passed on from AEL's environment, by name
cwd = "."                                  # default: the policy file's directory
timeout = "10s"                            # per request (default 60s)
trust_annotations = false                  # default
effects = { search = "read" }              # your classification, which wins
```

A server gets `PATH`, `HOME`, `LANG` (and `LC_ALL`, `TMPDIR` if set), then
`env_pass`, then `env`. Nothing else from AEL's environment reaches it, so a
token in your shell is not handed to every server.

## 2. Sync

```bash
ael mcp sync            # every configured server, or: ael mcp sync notes
ael mcp list
```

`sync` starts the server, asks for its tools (all pages of `tools/list`) and
writes `.ael/mcp/<server>.json` next to the policy. That is a normal
capability manifest. `ael check`, `ael run` and the other commands load it for
every server the policy configures.

| MCP | AEL |
|---|---|
| tool `searchNotes` of server `notes` | capability `mcp.notes.search_notes@1.0.0` |
| `inputSchema` property `maxResults` | input `max_results`, mapped back to `maxResults` when calling |
| `string`, `integer`, `number`, `boolean` | `String`, `Int`, `Float`, `Bool` |
| `array` of X | `List<X>` |
| object with only `additionalProperties: X` | `Map<String, X>` |
| anything else (objects, `anyOf`, ...) | `Any`: the server validates it |
| not in `required` | optional (`T?`); left out when not given |
| result | `McpResult {text, structured, content}`: the text parts joined, `structuredContent`, and every content item |

## 3. Effects: who decides

MCP's tool annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`,
`openWorldHint`) are claims made by the server, and the MCP specification
says to treat them as untrusted. AEL therefore decides as follows:

1. If `effects` in the policy names the tool, that is its effect.
2. Otherwise, with `trust_annotations = false` (the default), the tool is `external`, which needs approval under the default policy.
3. With `trust_annotations = true`:
   - `readOnlyHint` means `read`;
   - otherwise `destructiveHint` (true unless the server says false) means `irreversible`;
   - otherwise `openWorldHint` (true by default) means `external`, and its absence means `write`.

A tool counts as idempotent only if it is `read`, or the annotations are trusted
and say so.

## 4. Use it

```ael
workflow search_notes {
  input { word: String }
  permissions { mcp.notes: ["*"] }
  step hits { use mcp.notes.search  query: input.word  max_results: 5 }
  output { hits = hits.text }
}
```

`examples/mcp/` has this example, with a small standard-library server:

```bash
cd examples/mcp && ael mcp sync && ael run search_notes.ael -i word=local
```

## Drift

The manifest records a SHA-256 of each tool's input schema. On every call AEL
compares it with what the running server reports. If the tool is gone or its
schema changed, the step fails with `McpContractChanged`, and you have to sync
and check again. A server update cannot silently change what an
already-checked workflow sends.

A compiled IR (and a stored run) pins the contracts, including the server and
tool names, so `ael resume` uses the same binding.

## Errors

| Error | When |
|---|---|
| `McpUnavailable` | the server cannot start, exits, or is not in the policy |
| `McpTimeout` | no answer within `timeout`; the server is stopped and restarted on the next call |
| `McpToolError` | the tool returned `isError: true`; its text is in the message |
| `McpError` | the server answered with a JSON-RPC error |
| `McpContractChanged` | see "Drift" |

## Security

MCP servers are programs that run on your machine with your user's rights.
Configuring one in the policy is as much a decision of trust as installing a
capability implementation. AEL limits what reaches the server: only the tools a
workflow names, with checked arguments, after approval where the policy asks,
and only the environment you list. It cannot limit what the server itself does.
Run untrusted servers in a container of your own (for example
`command = ["docker", "run", "-i", "--rm", "--network", "none", "image"]`).
