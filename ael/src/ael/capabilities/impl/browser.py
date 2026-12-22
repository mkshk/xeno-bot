"""browser.fetch: a page rendered in headless Chromium, under the web rules for every request (see ael.browser)."""
from __future__ import annotations

from ... import browser, web


def fetch(args: dict, ctx) -> dict:
    policy = getattr(ctx, "policy", None)
    config = policy.browser if policy is not None else browser.BrowserConfig()
    web_config = policy.web if policy is not None else web.WebConfig()
    return browser.fetch(args["url"], config, web_config, lambda url: ctx.allowed("web.browse", url), log=ctx.log)
