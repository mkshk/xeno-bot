"""code.python: untrusted Python in a Docker container with no network (see ael.sandbox)."""
from __future__ import annotations

from ...sandbox import SandboxConfig, run


def python(args: dict, ctx) -> dict:
    policy = getattr(ctx, "policy", None)
    config = policy.sandbox if policy is not None else SandboxConfig()
    return run(config, args["code"], args.get("input"), log=ctx.log)
