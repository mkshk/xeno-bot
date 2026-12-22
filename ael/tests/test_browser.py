"""browser.fetch with a fake Playwright: every request the page makes goes through the gate.

These tests do not start a real browser (Playwright is an optional extra). They drive the same code paths:
the route handler, the checks before and after navigation, and the result."""
import pytest

from ael import browser, web
from ael.capabilities import Registry
from ael.permissions import URLPattern
from ael.policy import Policy, PolicyError
from ael.runtime.errors import CapabilityError, PermissionDenied

PAGE = "https://1.1.1.1/app"


class Request:
    def __init__(self, url, method="GET", navigation=False):
        self.url, self.method, self.navigation = url, method, navigation

    def is_navigation_request(self):
        return self.navigation


class Route:
    def __init__(self, request, log):
        self.request, self.log = request, log

    def continue_(self):
        self.log.append(("continue", self.request.method, self.request.url))

    def abort(self, reason):
        self.log.append(("abort", self.request.method, self.request.url))


class Page:
    def __init__(self, site, context):
        self.site, self.context, self.url = site, context, "about:blank"

    def goto(self, url, wait_until, timeout):
        plan = self.site["requests"]
        for i, req in enumerate([Request(url, navigation=True)] + plan):
            self.context.handler(Route(req, self.context.log))
            if i == 0 and self.context.log[-1][0] == "abort":  # only the main document fails the load
                raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        self.url = self.site.get("final", url)
        return type("Response", (), {"status": self.site.get("status", 200)})()

    def query_selector(self, sel):
        return True

    def inner_text(self, sel):
        return self.site["text"]

    def title(self):
        return self.site.get("title", "")


class Context:
    def __init__(self, site, options):
        self.site, self.options, self.log, self.handler, self.ws = site, options, [], None, False

    def route(self, pattern, handler):
        self.handler = handler

    def route_web_socket(self, pattern, handler):
        self.ws = True

    def new_page(self):
        return Page(self.site, self)


class FakePlaywright:
    def __init__(self, site):
        self.site, self.contexts, self.closed = site, [], False
        fake = self

        class Browser:
            def new_context(self, **options):
                ctx = Context(site, options)
                fake.contexts.append(ctx)
                return ctx

            def close(self):
                fake.closed = True

        self.chromium = type("Chromium", (), {"launch": lambda self_, headless: Browser()})()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Robots:
    def __init__(self, deny=()):
        self.deny, self.checked = deny, []

    def check(self, url, config, pace):
        self.checked.append(url)
        if any(url.startswith(d) for d in self.deny):
            raise PermissionDenied(f"robots.txt does not allow {url}", type="RobotsDisallowed")
        return 0.0


CONFIG = web.WebConfig(min_interval_ms=0)


def render(site, grants=("1.1.1.1",), robots=None, config=CONFIG):
    patterns = [URLPattern.parse(g) for g in grants]
    fake = FakePlaywright(site)
    out = browser.fetch(PAGE, browser.BrowserConfig(max_bytes=site.get("max", 1000)), config,
                        lambda u: any(p.matches(u) for p in patterns), robots=robots or Robots(),
                        pace=web.Pacer(), launcher=lambda: fake)
    return out, fake


def test_requests_are_filtered_by_grant_method_and_address():
    site = {"text": "Hello from JS", "title": "App", "requests": [
        Request("https://1.1.1.1/app.js"),
        Request("https://8.8.8.8/tracker.js"),            # not granted
        Request("https://1.1.1.1/api/save", "POST"),       # not a GET
        Request("http://127.0.0.1:11434/api/tags"),        # a local service
        Request("data:image/png;base64,AAAA"),
    ]}
    out, fake = render(site, grants=("1.1.1.1", "127.0.0.1:11434"))
    assert out["text"] == "Hello from JS" and out["title"] == "App" and out["status"] == 200
    log = fake.contexts[0].log
    assert [(a, u) for a, _, u in log] == [
        ("continue", PAGE), ("continue", "https://1.1.1.1/app.js"), ("abort", "https://8.8.8.8/tracker.js"),
        ("abort", "https://1.1.1.1/api/save"), ("abort", "http://127.0.0.1:11434/api/tags"),
        ("continue", "data:image/png;base64,AAAA")]
    assert out["blocked"] == 3
    assert any("private or local address" in b for b in out["blocked_requests"])
    options = fake.contexts[0].options
    assert options["accept_downloads"] is False and options["service_workers"] == "block"
    assert options["user_agent"].startswith("ael-runtime/") and fake.contexts[0].ws and fake.closed


def test_frames_and_navigations_obey_robots():
    robots = Robots(deny=("https://1.1.1.1/private",))
    site = {"text": "x", "requests": [Request("https://1.1.1.1/private/frame", navigation=True)]}
    out, fake = render(site, robots=robots)
    assert robots.checked == [PAGE, PAGE, "https://1.1.1.1/private/frame"]  # before loading, then each navigation
    assert out["blocked"] == 1 and "robots.txt does not allow" in out["blocked_requests"][0]
    with pytest.raises(PermissionDenied) as e:
        render({"text": "x", "requests": []}, robots=Robots(deny=(PAGE,)))
    assert e.value.type == "RobotsDisallowed"


def test_the_page_and_where_it_ends_must_be_granted():
    with pytest.raises(PermissionDenied, match="web.browse grant"):
        render({"text": "x", "requests": []}, grants=("example.com",))
    with pytest.raises(PermissionDenied, match="ended at https://8.8.8.8/"):
        render({"text": "x", "requests": [], "final": "https://8.8.8.8/"})
    with pytest.raises(CapabilityError) as e:
        render({"text": "x", "requests": [], "status": 503})
    assert e.value.type == "HTTPError" and e.value.retryable


def test_text_is_capped():
    out, _ = render({"text": "é" * 1000, "requests": [], "max": 11})
    assert out["truncated"] and out["text"] == "é" * 5


def test_without_playwright_the_error_says_how_to_install():
    import importlib.util

    if importlib.util.find_spec("playwright") is not None:
        pytest.skip("Playwright is installed here")
    with pytest.raises(CapabilityError) as e:
        browser.fetch(PAGE, browser.BrowserConfig(), CONFIG, lambda u: True, robots=Robots(), pace=web.Pacer())
    assert e.value.type == "BrowserUnavailable" and "playwright install chromium" in str(e.value)


def test_contract_and_policy():
    spec = Registry.default().resolve("browser.fetch")
    assert spec.effect == "read" and [(p.scope, p.target) for p in spec.permissions] == [("web.browse", "url")]
    p = Policy.from_dict({"permissions": {"web.browse": ["example.com"]},
                          "browser": {"timeout": "45s", "wait_until": "networkidle"}}, base="/")
    assert p.browser.timeout_ms == 45_000 and p.browser.wait_until == "networkidle"
    assert "robots.txt obeyed" in p.describe()
    with pytest.raises(PolicyError):
        Policy.from_dict({"browser": {"wait_until": "forever"}}, base="/")
