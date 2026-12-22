# AEL security model

AEL treats every workflow as untrusted input, whether a person wrote it or a
model generated it. A workflow can describe what it wants. Only the person
running AEL decides what it gets.

> Implemented as of v0.7 (PR 11): everything in this document except the
> sections marked *planned*.

## Trust boundaries

| Source | Trusted? | Can grant permissions? |
|---|---|---|
| The policy file (`ael.toml`, or `--policy`) | yes: written by the operator | yes: it sets the maximum |
| Capability manifests (built-in, `AEL_MANIFEST_PATH`, `--manifest`) | yes: operator configuration | no: they only *require* scopes |
| Workflow source and compiled IR | **no** | no: they can only narrow |
| Output of the planner (`ael draft`) | **no** | no: it goes through the same checks, and is never run by the planner |
| What a model-backed agent asks for (tool calls, results) | **no** | no: each call is checked like a step, with the agent's narrowed permissions |
| MCP servers listed in the policy | trusted to run, like implementations | no. Their tool annotations are **not** trusted unless `trust_annotations` |
| Web pages, and what a page's scripts request | **no** | no: every request is checked against the grants |
| Capability results | no: validated against the contract | no |

## Layers of defence

1. **Static checks** (`ael check`). Each step's capability exists. Its arguments are type-checked. Every scope it needs is declared in the workflow's `permissions`. `read_only` and `none` rule out effects. Recursion is impossible and loops are bounded.
2. **Before the run**:
   - the IR is validated, so a hand-edited document cannot break scheduling invariants;
   - inputs are checked against their types;
   - every capability the run could reach must have an implementation;
   - every scope the workflow needs must be non-empty after narrowing.
   
   Nothing starts until all of these pass.
3. **Narrowing.** Effective permissions are *policy ∩ workflow grants*. A sub-workflow gets *caller ∩ its own grants*, and an agent, deterministic or model-backed, gets *caller ∩ the agent's grants*. A workflow cannot grant itself anything: a grant the policy does not cover simply disappears.
4. **Every call is checked at run time.** Before each capability call, the runtime checks every argument a permission applies to (its `target`, such as `path`) against the effective permissions, using the actual value.
   - Paths are resolved with `realpath`, so `..` and symbolic links cannot escape a granted directory.
   - Implementations re-check every extra path they touch. For example, `filesystem.scan` skips entries whose real location is outside the grant, and logs that it did.
5. **Approvals.** By default, effects classed `irreversible` or `external` need approval, plus any capability the policy lists. The step waits in `WAITING_FOR_APPROVAL` until the approver answers.
   - `ael run` asks on a terminal.
   - `--yes` approves everything the policy guards.
   - With no terminal and no `--yes`, the request is stored and the run pauses (`waiting`) until someone runs `ael approve`, then `ael resume`. With `--no-store`, the answer is no (`ApprovalDenied`).
   - A decision covers exactly the arguments that were shown: if a resumed run reaches the same node with different arguments, it asks again.
   - **After an interruption**, a step whose effect is not `read` and that is not `idempotent` is not run again on resume without approval, whatever the policy says, because its effect may already have happened. The same applies when it already succeeded with different arguments. See RUNTIME_SPEC.md, "Resume".
6. **Contracts are enforced.** Results that do not match the declared output type fail the step (`ContractViolation`).
7. **No silent failures.** Every failure is a typed error record, and fail-fast cancels the rest of the run. Loops over their limit fail instead of truncating.

## The policy file

With no policy, **nothing that needs a permission scope can run**. Pure
capabilities such as `data.hash` still work.

`ael run` reads `./ael.toml` from the current directory only. It deliberately
does not search parent directories, so a stray file higher up can never widen
access. `ael policy` shows the policy in effect.

```toml
[permissions]
"filesystem.read"  = ["data", "~/Documents"]   # relative to this file's directory
"filesystem.write" = ["out"]

[approvals]
effects      = ["irreversible", "external"]   # the default
capabilities = ["filesystem.write"]           # ask before writes too

[limits]
max_workers    = 4
max_iterations = 1000
max_file_bytes = 10485760
timeout        = "30m"

[resources]
gpu = 1
```

Paths in the policy are relative to the policy file. Paths in a workflow and its
inputs are relative to the directory `ael run` is started in.

## Filesystem capabilities

- **Writing and copying** never replace a file with different content unless the step passes `overwrite: true`.
  - Writing identical content again succeeds with `created: false`, so re-runs are safe.
  - Writes are atomic: a temporary file is written in the same directory, then renamed into place.
  - Missing parent directories of a granted target are created.
- **`filesystem.delete`** is `irreversible`, so it needs approval by default. It removes files only, never directories.
- **Reads** are capped by `max_file_bytes`.

## Implementations

A manifest's `implementation` is imported only from allowed module prefixes
(`ael.capabilities.impl.` by default). Mocks and Python bindings are explicit
choices made by whoever constructs the runtime.

## Models

- Model capabilities run only if the policy has a `[models]` section. A workflow chooses a role, never a model, a server or a key.
- **Local by default.** Before every request, the server's address is resolved. A public address is refused (`RemoteModelRefused`) unless the policy sets `models.allow_remote = true`. AEL has no cloud dependency, and does not acquire one silently.
- API keys, for servers that want one, are read from the environment variable the role names (`api_key_env`). They never appear in the policy, the workflow, the IR or the run store.
- Model output is untrusted. Structured replies are validated against the schema before any step sees them, and a model cannot raise permissions: everything it produces is data.
- Model results are stored in the run store like any step result. Prompts are rebuilt from stored arguments, so treat the store as holding the documents you sent to the model.
- Input longer than `max_input_chars` is refused, never truncated silently.

## The planner

`ael draft` asks a local model for a workflow. What comes back is treated as
untrusted input:

- It is parsed and checked like hand-written source, and accepted only when it has no errors.
- It is written out as text. The planner never runs it.
- Running it is a separate, explicit `ael run`, under the policy, with approvals. `ael run --dry-run` first runs it on synthesized results that touch nothing.
- Permissions a draft declares can only narrow the policy, like those of any other workflow.
- The model sees the language reference and the capability catalog, plus the policy's grants only with `--policy-hint`.

A dry run binds every capability to a synthesized implementation and refuses
any real one, so a dry run cannot read, write or call anything.

## Agents

A model-backed agent lets a model choose which tool to call next and with
which arguments. That choice is untrusted input:

- The model can only call the tools the agent lists. Their scopes are checked statically against the caller, like any step's (E0304), and the policy must grant them.
- Each call is checked against the tool's contract, then executed as an ordinary step. Its actual arguments are checked against the narrowed permissions, approvals apply, a `read_only` agent cannot run effects, and the call is recorded.
- A denied call is reported to the model as text. It cannot be retried into success: the same arguments are denied again, and a stored denial stands.
- Budgets (`max_iterations`, `tool_calls`, `model_calls`, `tokens`) and the agent's timeout bound how long the model can keep going.
- Tool results are sent to the model, so the same applies as for model capabilities: treat the run store as holding them.
- A model can still be led astray by what it reads. A file can contain text written to steer it (prompt injection). The permissions and approvals above are what limit the damage: give agents only the tools and scopes they need, and keep `irreversible` and `external` effects behind approval.

## The code sandbox

`code.python` runs code a workflow carries, which may be model-generated, so
it never runs on the host. Each call starts a fresh container:

- `--network none`: no network interfaces apart from loopback;
- no host directories mounted. The input goes in on stdin as JSON, and the output comes back on stdout;
- a read-only root filesystem and a 64 MB `/tmp` (tmpfs, `nosuid`, `nodev`);
- runs as `nobody` (65534), with `--cap-drop ALL` and `no-new-privileges`;
- memory without swap (default 256 MB), CPUs (1), processes (64), open files (256), file size (64 MB) and wall time (30 s), after which the container is killed and removed;
- `--pull never`: the image must already be present, so AEL never downloads anything itself;
- output is capped (`max_output_bytes`), inside the container and when read, and the result says when it was cut.

The limits come only from the policy's `[sandbox]` section; a workflow cannot
change them. The scope `code.python` must be granted. Its effect is `read`, so
by default it needs no approval: add `approvals.capabilities = ["code.python"]`
to ask every time (the example policy does).

What this does not protect against: a container shares the host's kernel, so a
kernel exploit can escape it. That is the limit of Docker's isolation (default
seccomp profile, namespaces, cgroups). For hostile code, use a VM-backed runtime
(gVisor's `runsc`, Kata) as Docker's default runtime, or do not grant the scope.
Anyone who can talk to the Docker daemon controls the host: AEL uses the
`docker` CLI with your user's access.

## Web fetching

`web.fetch` reads pages on the operator's behalf, so it follows both the
grants and the sites' wishes:

- The URL, and every redirect target, must match a `web.fetch` grant: a host (`example.com`), its subdomains (`*.example.com`), or a scheme, host and path prefix (`https://example.com/docs`). Grants narrow by intersection like any other.
- **robots.txt** (RFC 9309) is read before the first request to each host and cached for 24 hours:
  - its rules for the user agent apply, and so does its `Crawl-delay`;
  - 401 and 403 count as "access restricted", so nothing is fetched;
  - any other 4xx means there are no rules;
  - 5xx or no answer means nothing is fetched until it can be read.
- Requests to the same host are spaced at least `web.min_interval` apart (1 s by default) within one AEL process.
- **Private and local addresses** (loopback, RFC 1918, link-local, ...) are refused unless the policy sets `web.allow_private = true`. This keeps a workflow from reaching services on your machine or network, such as a model server, a router or cloud metadata. The host is resolved once, every address it returns is checked, and the connection goes to the checked address, so DNS rebinding cannot switch it.
- Only GET over http(s), at most 5 redirects, text content only, a capped body (`web.max_bytes`). TLS certificates are verified. Proxy variables are ignored.
- The user agent is `ael-runtime/<version>`, without contact details. Set `web.user_agent` to add one if you fetch at volume.

## The browser

`browser.fetch` runs a page's JavaScript in headless Chromium, so the web
rules apply to every request the page makes, not only the first one:

- the page URL needs a `web.browse` grant, and robots.txt, pacing and the private-address rule apply as for `web.fetch`;
- a route handler sees every request (scripts, styles, images, XHR, frames). It aborts any request that:
  - is not GET or HEAD, so scripts cannot submit forms or POST;
  - is not http(s);
  - matches no `web.browse` grant;
  - goes to a host that resolves to a private address. A page cannot use your browser to reach your router or your model server.
- frames and navigations also need robots.txt's permission;
- the final URL must be granted;
- a fresh profile is used for each call, with no downloads, no service workers and no permission prompts. WebSockets are closed when the installed Playwright can intercept them;
- `data:` and `blob:` URLs never leave the browser and are allowed.

The result counts the blocked requests and lists the first 50, with reasons.

Limits:
- Chromium resolves names itself. The address check happens in the route handler, just before Chromium connects, so a DNS answer that changes in between is not caught here (unlike `web.fetch`, which connects to the checked address).
- The page's JavaScript runs inside Chromium's own sandbox.

## MCP servers

Tools of MCP servers become capabilities through `ael mcp sync` (see MCP.md):

- **Configuring a server is a decision of trust.** It runs as a local process with your rights, started from the policy's argument list (never through a shell).
- **Environment:** it gets `PATH`, `HOME`, `LANG`, plus what `env` and `env_pass` give it, and nothing else from AEL's environment.
- **Annotations:** a tool's effect comes from the policy's `effects`. Without that, it is `external`, so it needs approval by default, unless the operator sets `trust_annotations`.
- **Scopes:** every tool needs the scope `mcp.<server>`, statically and at run time.
- **Drift:** input schemas are pinned by hash. A tool that changed or disappeared fails with `McpContractChanged` instead of receiving arguments checked against an old schema.
- **What the server sends back** is data, like any capability result. Server requests for sampling, roots or elicitation are refused.

## Watching directories

`ael watch DIR FILE --file-input NAME` runs a workflow for each new or changed
file in `DIR`:
- The policy must grant `filesystem.read` on `DIR`.
- Every run is an ordinary stored run under the same policy. With no terminal and no `--yes`, approvals wait in the store.
- Symbolic links and hidden files are skipped.
- A file whose run failed is not retried until its content changes, so a broken file cannot make the watcher loop.

## The run store

The store (`.ael/runs.sqlite3` by default, or `$AEL_STORE`) holds every run's
IR, inputs, step results, events and approval decisions. Treat it like the
data it contains: a step result can include the content of a file that was
read. When AEL creates a SQLite store, the file is readable by its owner only
(0600, in a 0700 directory if AEL creates that too). A
Postgres URL in `--store` or `$AEL_STORE` carries its password: prefer a
`~/.pgpass` file or the `PGPASSWORD` variable to a password in shell history.

Anyone who can write to the store can approve steps. `ael approve` records the
local user name as the decider.

Replay calls no capability, so it needs no permissions. Resume runs under the
policy in force *now* (the run's `ael.toml`, or `--policy`), not the one the
run started with: revoking a grant takes effect on resume.

## Known limits

- **Checks happen just before each call.** A process outside AEL that swaps a directory for a symlink in the moment between the check and the call can defeat it. Run AEL as a user whose OS permissions match what you would grant.
- **Timeouts cannot stop sync code.** A synchronous implementation that hangs keeps its thread busy after the timeout fires. The step still fails on time.
- **Other resources** (scopes outside `filesystem.*` and `web.*`) are matched as exact strings, or `*`.
- **The rate limit is per process.** Two AEL processes fetching from the same host each keep their own spacing.

## Planned

Nothing further is planned in this series. Ideas for later are in ROADMAP.md.
