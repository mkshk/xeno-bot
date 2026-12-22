# Capabilities

A **capability** is the only way an AEL workflow can affect anything outside
itself. Capabilities are described by **contracts** in JSON manifest files. The
compiler knows capabilities only through these files: nothing in it names a
specific one.

> Status: contracts, manifests, the registry, the static checks and the run-time
> checks are implemented. Every built-in contract has a real implementation. The
> model-backed ones (`llm.*`, `data.extract`) need a `[models]` section in the
> policy (see MODELS.md), or a mock.

## Where manifests come from

The registry is built from three sources, in order:

1. The built-in manifests in `src/ael/capabilities/manifests/*.json`.
2. Every file or directory listed in `AEL_MANIFEST_PATH`, separated by `:` (or `;` on Windows).
3. Every `--manifest PATH` given to `ael check` or `ael capabilities`.

A manifest that fails validation stops the CLI with exit code 2 and an error
message. It is never partly loaded.

```bash
ael capabilities list
ael capabilities describe filesystem.scan@1
ael capabilities describe filesystem.copy --json
```

## Manifest format

```json
{
  "manifest_version": 1,
  "description": "optional",
  "types": {
    "File": {"path": "Path", "name": "String", "size": "Int"}
  },
  "capabilities": [
    {
      "name": "filesystem.scan",
      "version": "1.0.0",
      "description": "List files under a directory that match a glob pattern.",
      "input": {
        "path": {"type": "Path", "description": "Directory to scan"},
        "pattern": {"type": "String", "default": "*"},
        "note": "String?"
      },
      "output": "List<File>",
      "effect": "read",
      "idempotent": true,
      "permissions": [{"scope": "filesystem.read", "target": "path"}],
      "timeout": "30s",
      "resources": []
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `name` | Dotted lower-case name, for example `filesystem.scan`. |
| `version` | `MAJOR.MINOR.PATCH`. In a workflow, `use x@1` picks the newest `1.*.*`, and `use x@1.2` picks the newest `1.2.*`. Without a pin the newest version is used. |
| `input` | Parameters. Types are written in AEL syntax. A parameter is required unless it has a `default` or an optional type (`T?`). The shorthand `"p": "Path"` is allowed. |
| `output` | The result type, or `{"from_arg": "schema"}` when the result has the shape of a schema passed as an argument of type `Schema` (used by `data.extract`). |
| `effect` | `read`, `write`, `external` (leaves the machine) or `irreversible`. |
| `idempotent` | Whether repeating a call with the same arguments has no further effect. Defaults to true for `read` and false otherwise. Used for retry warnings and safe resume. |
| `permissions` | The scopes the capability needs. `target` names the input that holds the resource (for example a path), so the runtime can check the actual value against what was granted. |
| `timeout` | The default timeout, as a duration. A step's `timeout:` overrides it. |
| `resources` | Shared resources the call occupies, for example `gpu`. The runtime serialises calls that use the same resource. |
| `implementation` | `module:function`. The runtime imports it only from an allowed module prefix (`ael.capabilities.impl.` by default). |

`types` declares record types (CamelCase) that capabilities and workflows can
use. A type may refer to types declared before it, including types from
manifests loaded earlier.

### Validation rules

- Names, versions and scopes must be well formed. Unknown keys are rejected.
- Types must parse and every name in them must resolve.
- **A capability whose effect is not `read` must declare at least one permission scope.** Side effects are therefore always gated.
- A permission `target` must be one of the capability's inputs.
- The same `name@version` cannot be defined twice.

## What the checker enforces with contracts

| Check | Code |
|---|---|
| The capability exists, or the pinned version exists | E0301, E0309 |
| Every argument is known | E0212, with a "did you mean" hint |
| Every required argument is present | E0213 |
| Argument types match | E0214 |
| A `Schema` argument names a declared schema | E0218 |
| `check` clauses use a capability whose effect is `read` | E0217 |
| Every scope a step needs is granted by the workflow's `permissions` | E0304, E0305 |
| `permissions: read_only` allows only `read` effects; `permissions: none` allows no scoped capability | E0306 |
| Permission blocks name only scopes some capability declares | E0302 |
| Retrying a non-idempotent effect produces a warning | W0201 |

Whether a concrete path falls inside a granted path is checked by the runtime
against the actual values just before each call, because the paths are usually
not known until then. See SECURITY.md.

## Built-in contracts

| Capability | Effect | Scopes |
|---|---|---|
| `filesystem.scan` | read | filesystem.read |
| `filesystem.read` | read | filesystem.read |
| `filesystem.exists` | read | filesystem.read |
| `filesystem.stat` | read | filesystem.read |
| `filesystem.write` | write | filesystem.write |
| `filesystem.copy` | write | filesystem.read (`from`), filesystem.write (`to`) |
| `filesystem.delete` | irreversible | filesystem.delete |
| `document.extract_text` | read | filesystem.read |
| `data.hash` | read | none |
| `data.parse_json` | read | none |
| `data.to_json` | read | none |
| `data.extract` | read, resource `gpu` | none (models come from the policy's `[models]`) |
| `llm.generate` | read, resource `gpu` | none (as above) |
| `llm.classify` | read, resource `gpu` | none (as above) |
| `llm.embed` | read, resource `gpu` | none (as above) |
| `vector.rank` | read | none |
| `code.python` | read, resource `sandbox` | code.python |
| `web.fetch` | read | web.fetch (`url`) |
| `browser.fetch` | read, resource `browser` | web.browse (`url`) |
| `mcp.<server>.<tool>` | from the policy, else `external` (see MCP.md) | mcp.<server> |

Model-backed capabilities need no permission scope: they read nothing and
write nothing outside the run. What gates them is the policy's `[models]`
section. Without it they cannot run, and only the models it names, on local or
private servers, can be used. See MODELS.md.

`code.python` runs Python in a fresh Docker container with no network and no
host files. The code gets `INPUT` (a JSON value), sets `RESULT` (a JSON value),
and can print. It returns `CodeResult {stdout, stderr, result, exit_code,
duration_ms, truncated}`. A non-zero exit fails the step (`CodeFailed`), and so
does running past the time limit (`SandboxTimeout`). If Docker or the image is
missing, the error is `SandboxUnavailable`. Its effect is `read` because it
cannot touch anything outside its container. The `code.python` scope is what
allows it, and the policy can also require approval for it. Limits come from
the policy's `[sandbox]` section. See SECURITY.md, "The code sandbox".

`web.fetch` GETs one http(s) URL and returns `WebPage {url, final_url, status,
content_type, title, text, bytes, truncated}`, with HTML converted to text. The
`web.fetch` grants are URL patterns: `example.com`, `*.example.com`, or a prefix
such as `https://example.com/docs`. It obeys robots.txt, spaces out requests to
a host and refuses private addresses. Its errors are `RobotsDisallowed`,
`RobotsUnavailable`, `PrivateAddressRefused`, `HTTPError` (retryable for 429 and
5xx), `UnsupportedContent` and `FetchFailed`. Settings come from `[web]`. See
SECURITY.md, "Web fetching".

`browser.fetch` renders a page in headless Chromium for pages that need
JavaScript, and returns `BrowserPage {url, final_url, status, title, text,
truncated, blocked, blocked_requests}`. It is optional
(`pip install 'ael[browser]' && playwright install chromium`); without it the
error is `BrowserUnavailable`. Its grants are the `web.browse` scope, which
uses the same URL patterns as `web.fetch`, and every request the page makes
must match them. See SECURITY.md, "The browser".

## MCP tools

`ael mcp sync` turns the tools of MCP servers configured in the policy into
capabilities named `mcp.<server>.<tool>`. Each needs the scope `mcp.<server>`
and returns `McpResult`. A contract may carry a `binding` object, data for its
implementation (here the server, the tool, the argument names and a schema
hash), which reaches the implementation as `ctx.contract["binding"]`. See
MCP.md.
