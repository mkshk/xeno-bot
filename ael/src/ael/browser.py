"""Rendering pages in a headless browser: `browser.fetch`. Optional: `pip install 'ael[browser]'`, then
`playwright install chromium`.

For pages that need JavaScript. Fetching with `web.fetch` is preferred: it is
smaller, faster and needs no browser. The rules are those of `web.fetch`,
applied to **every request the page makes**, not only the first:

- the page URL must match a `web.browse` grant, robots.txt must allow it, and requests to its host are paced;
- each request the page makes (scripts, styles, images, XHR, frames) goes through a route handler and is
  aborted unless it is GET or HEAD, over http(s), matches a `web.browse` grant, and its host does not resolve
  to a private address (unless `web.allow_private`). Frames and navigations must also pass robots.txt;
- no downloads, no service workers, no permission prompts, a fresh profile per call. WebSockets are closed
  when the installed Playwright can intercept them;
- after loading, the final URL must still be granted.

The result says how many requests were blocked. Limits: `[browser]` in the policy.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from . import web
from .runtime.errors import AELRuntimeError, CapabilityError, PermissionDenied

KEYS = {"timeout", "max_bytes", "wait_until"}
WAITS = ("load", "domcontentloaded", "networkidle")
INSTALL = "pip install 'ael[browser]' && playwright install chromium"


@dataclass(frozen=True)
class BrowserConfig:
    timeout_ms: int = 30_000
    max_bytes: int = 2_000_000
    wait_until: str = "load"

    @classmethod
    def from_dict(cls, data: dict, where: str, duration: Callable[[Any, str], int]) -> "BrowserConfig":
        if not isinstance(data, dict):
            raise ValueError(f"{where}: [browser] must be a table")
        unknown = set(data) - KEYS
        if unknown:
            raise ValueError(f"{where}: unknown [browser] keys {', '.join(sorted(unknown))}")
        out: dict[str, Any] = {}
        if "timeout" in data:
            out["timeout_ms"] = duration(data["timeout"], "browser.timeout")
        if "max_bytes" in data:
            if isinstance(data["max_bytes"], bool) or not isinstance(data["max_bytes"], int) or data["max_bytes"] < 1:
                raise ValueError(f"{where}: browser.max_bytes must be a positive whole number")
            out["max_bytes"] = data["max_bytes"]
        if "wait_until" in data:
            if data["wait_until"] not in WAITS:
                raise ValueError(f"{where}: browser.wait_until must be one of {', '.join(WAITS)}")
            out["wait_until"] = data["wait_until"]
        return cls(**out)


class Gate:
    """Decides every request a page makes. Thread-safe; remembers host checks for the call."""

    def __init__(self, config: web.WebConfig, allowed: Callable[[str], bool], robots: web.Robots, pace: web.Pacer):
        self.config, self.allowed, self.robots, self.pace = config, allowed, robots, pace
        self.lock = threading.Lock()
        self.hosts: dict[tuple[str, int], str | None] = {}  # (host, port) -> refusal reason, None if fine
        self.blocked: list[str] = []

    def reason(self, url: str, method: str, navigation: bool) -> str | None:
        """Why the request must be aborted, or None to let it through."""
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob", "about"):
            return None  # never leaves the browser
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return f"scheme {parts.scheme!r}"
        if method not in ("GET", "HEAD"):
            return f"method {method}"
        if not self.allowed(url):
            return "no web.browse grant"
        key = (parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80))
        with self.lock:
            known = key in self.hosts
            why = self.hosts.get(key)
        if not known:
            try:
                web.resolve(key[0], key[1], self.config.allow_private)
                why = None
            except PermissionDenied as exc:
                why = exc.message
            except CapabilityError as exc:
                why = exc.message
            with self.lock:
                self.hosts[key] = why
        if why:
            return why
        if navigation:
            try:
                self.robots.check(url, self.config, self.pace)
            except AELRuntimeError as exc:
                return exc.message
        return None

    def route(self, route) -> None:
        request = route.request
        why = self.reason(request.url, request.method, request.is_navigation_request())
        if why is None:
            route.continue_()
            return
        with self.lock:
            self.blocked.append(f"{request.method} {request.url}: {why}")
        route.abort("blockedbyclient")


def _launch():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise CapabilityError(f"browser.fetch needs Playwright, which is not installed ({INSTALL})",
                              type="BrowserUnavailable", retryable=False) from None
    return sync_playwright()


def fetch(url: str, config: BrowserConfig, web_config: web.WebConfig, allowed: Callable[[str], bool],
          log: Callable[..., None] = lambda *a, **k: None, robots: web.Robots = web.ROBOTS,
          pace: web.Pacer = web.PACER, launcher: Callable[[], Any] = _launch) -> dict:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CapabilityError(f"browser.fetch only opens http and https URLs, not {url!r}", type="InputError",
                              retryable=False)
    if not allowed(url):
        raise PermissionDenied(f"browser.fetch needs a web.browse grant covering {url}")
    web.resolve(parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80),
                web_config.allow_private)
    delay = robots.check(url, web_config, pace)
    pace.wait(url, max(web_config.min_interval_ms / 1000, delay))
    gate = Gate(web_config, allowed, robots, pace)
    manager = launcher()
    try:
        pw = manager.__enter__()
    except AELRuntimeError:
        raise
    except Exception as exc:
        raise CapabilityError(f"the browser could not start: {exc} ({INSTALL})", type="BrowserUnavailable",
                              retryable=False) from None
    try:
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as exc:
            raise CapabilityError(f"Chromium could not start: {str(exc)[:500]} ({INSTALL})",
                                  type="BrowserUnavailable", retryable=False) from None
        try:
            context = browser.new_context(user_agent=web_config.user_agent, accept_downloads=False,
                                          service_workers="block", permissions=[])
            context.route("**/*", gate.route)
            if hasattr(context, "route_web_socket"):
                context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            try:
                response = page.goto(url, wait_until=config.wait_until, timeout=config.timeout_ms)
            except Exception as exc:
                if gate.blocked and not gate.allowed(url):
                    raise PermissionDenied(f"{url}: {gate.blocked[0]}") from None
                raise CapabilityError(f"{url} did not load: {str(exc)[:300]}", type="FetchFailed",
                                      retryable=True) from None
            final = page.url
            if final != url and not allowed(final):
                raise PermissionDenied(f"{url} ended at {final}, which no web.browse grant covers")
            status = response.status if response is not None else 0
            if status and not 200 <= status < 300:
                raise CapabilityError(f"{final} answered HTTP {status}", type="HTTPError",
                                      retryable=status == 429 or status >= 500)
            text = page.inner_text("body") if page.query_selector("body") else ""
            title = page.title() or None
        finally:
            browser.close()
    finally:
        manager.__exit__(None, None, None)
    data = text.encode("utf-8")
    truncated = len(data) > config.max_bytes
    if truncated:
        text = data[:config.max_bytes].decode("utf-8", "ignore")
    log("rendered", url=final, status=status, blocked=len(gate.blocked))
    return {"url": url, "final_url": final, "status": status, "title": title, "text": text,
            "truncated": truncated, "blocked": len(gate.blocked), "blocked_requests": gate.blocked[:50]}
