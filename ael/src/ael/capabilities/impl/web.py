"""web.fetch: one page over http(s), under robots.txt, a per-host rate limit and the grants (see ael.web)."""
from __future__ import annotations

from ... import web


def fetch(args: dict, ctx) -> dict:
    policy = getattr(ctx, "policy", None)
    config = policy.web if policy is not None else web.WebConfig()
    return web.fetch(args["url"], config, lambda url: ctx.allowed("web.fetch", url), args.get("max_bytes"),
                     log=ctx.log)
