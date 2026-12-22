# Capabilities

A **capability** is the only way an AEL workflow can affect anything outside
itself. Capabilities are described by **contracts** in JSON manifest files. The
compiler knows capabilities only through these files: nothing in it names a
specific one.

> Status: contracts, manifests, the registry and the static checks are
> implemented. Of the built-in contracts, `data.hash`, `data.parse_json` and
> `data.to_json` have real implementations. `filesystem.*` and `document.*` arrive
> in PR 5, and the model-backed `data.extract` in PR 7. Until then, use mocks (see
> RUNTIME_SPEC.md).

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
against the values at run time (PR 5), because the paths are usually not known
until then.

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
| `data.extract` | read, resource `gpu` | none |

## Planned: MCP bridge (PR 11)

The MCP tool annotations map directly onto these fields:

| MCP annotation | AEL field |
|---|---|
| `inputSchema` | `input` |
| `outputSchema` | `output` |
| `readOnlyHint` | `effect: read` |
| `destructiveHint` | `effect: irreversible` |
| `idempotentHint` | `idempotent` |
| `openWorldHint` | `effect: external` |

A bridge can therefore generate manifests from an MCP server's tool list.
