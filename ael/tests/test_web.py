"""web.fetch: URL grants, robots.txt, pacing, private addresses, redirects, content."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ael import web
from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import lower
from ael.permissions import PermissionSet, URLPattern
from ael.policy import Policy, PolicyError
from ael.runtime import Bindings, RunOptions, Runtime
from ael.runtime.errors import CapabilityError, PermissionDenied

REG = Registry.default()


class Site:
    """A local web server: pages[path] = (status, headers, body)."""

    def __init__(self):
        self.pages = {}
        self.hits = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.hits.append((self.path, self.headers.get("User-Agent")))
                status, headers, body = site.pages.get(self.path, (404, {}, b"not found"))
                body = body.encode() if isinstance(body, str) else body
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.httpd.server_address[1]}"
        self.url = f"http://{self.host}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def page(self, path, body, status=200, content_type="text/html; charset=utf-8", **headers):
        self.pages[path] = (status, {"Content-Type": content_type, **headers}, body)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def fresh_state():
    web.ROBOTS.reset()
    web.PACER.reset()


CONFIG = web.WebConfig(allow_private=True, min_interval_ms=0)


class Clock:
    def __init__(self):
        self.now, self.slept = 100.0, []

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.now += s


def get(site, path, config=CONFIG, allowed=lambda url: True, **kw):
    kw.setdefault("robots", web.Robots())
    kw.setdefault("pace", web.Pacer())
    return web.fetch(site.url + path, config, allowed, **kw)


# ------------------------------------------------------------------ URL grants


@pytest.mark.parametrize("pattern,url,ok", [
    ("example.com", "https://example.com/a?b", True),
    ("example.com", "http://example.com", True),
    ("example.com", "https://evil.com/?example.com", False),
    ("example.com", "https://example.com.evil.com/", False),
    ("example.com", "https://example.com@evil.com/", False),
    ("example.com", "ftp://example.com/", False),
    ("example.com", "https://example.com:8443/", False),
    ("*.example.com", "https://a.b.example.com/", True),
    ("*.example.com", "https://example.com/", False),
    ("https://example.com/docs", "https://example.com/docs/x", True),
    ("https://example.com/docs", "https://example.com/docs", True),
    ("https://example.com/docs", "https://example.com/docsx", False),
    ("https://example.com/docs", "http://example.com/docs", False),
    ("127.0.0.1:8000", "http://127.0.0.1:8000/x", True),
])
def test_url_patterns(pattern, url, ok):
    assert URLPattern.parse(pattern).matches(url) is ok


def test_url_grants_only_narrow():
    policy = PermissionSet({"web.fetch": ["example.com", "*.wiki.org"]})
    workflow = PermissionSet({"web.fetch": ["https://example.com/docs", "en.wiki.org", "other.com", "*.x.wiki.org"]})
    assert policy.intersect(workflow).grants == {"web.fetch": ["*.x.wiki.org", "en.wiki.org",
                                                               "https://example.com/docs"]}
    assert workflow.intersect(policy).grants == policy.intersect(workflow).grants
    assert PermissionSet({"web.fetch": ["*"]}).intersect(workflow).grants == workflow.grants


# ------------------------------------------------------------------ fetching


def test_html_becomes_text(site):
    site.page("/a", "<html><head><title> Cats </title><style>x{}</style></head><body><h1>Cats</h1>"
                    "<p>They   purr.</p><script>evil()</script><ul><li>one</li><li>two &amp; three</li></ul></body>")
    page = get(site, "/a")
    assert page["title"] == "Cats" and page["status"] == 200 and page["content_type"] == "text/html"
    assert page["text"] == "Cats\n\nThey purr.\n\none\n\ntwo & three"
    assert page["truncated"] is False and site.hits[-1][1] == "ael-runtime/0.6"


def test_plain_text_json_limits_and_errors(site):
    site.page("/t", "x" * 100, content_type="text/plain")
    page = get(site, "/t", max_bytes=10)
    assert page["text"] == "x" * 10 and page["truncated"] and page["bytes"] == 10
    site.page("/j", '{"a": 1}', content_type="application/ld+json")
    assert get(site, "/j")["text"] == '{"a": 1}'
    site.page("/img", b"\x89PNG", content_type="image/png")
    with pytest.raises(CapabilityError) as e:
        get(site, "/img")
    assert e.value.type == "UnsupportedContent"
    with pytest.raises(CapabilityError) as e:
        get(site, "/missing")
    assert e.value.type == "HTTPError" and not e.value.retryable
    site.page("/busy", "later", status=503)
    with pytest.raises(CapabilityError) as e:
        get(site, "/busy")
    assert e.value.type == "HTTPError" and e.value.retryable


def test_private_addresses_are_refused_by_default(site):
    site.page("/a", "hi")
    with pytest.raises(PermissionDenied) as e:
        get(site, "/a", config=web.WebConfig(min_interval_ms=0))
    assert e.value.type == "PrivateAddressRefused" and "web.allow_private" in str(e.value)
    assert site.hits == []


def test_redirects_are_followed_only_to_granted_urls(site):
    site.page("/old", "", status=301, Location="/new")
    site.page("/new", "moved here", content_type="text/plain")
    site.page("/away", "", status=302, Location="http://elsewhere.invalid/x")
    grant = URLPattern.parse(site.host)
    page = get(site, "/old", allowed=grant.matches)
    assert page["final_url"] == site.url + "/new" and page["text"] == "moved here"
    with pytest.raises(PermissionDenied, match="redirects to http://elsewhere.invalid/x"):
        get(site, "/away", allowed=grant.matches)
    site.page("/loop", "", status=302, Location="/loop")
    with pytest.raises(CapabilityError, match="more than 5 redirects"):
        get(site, "/loop")
    with pytest.raises(CapabilityError, match="only fetches http"):
        web.fetch("file:///etc/passwd", CONFIG, lambda u: True)


# ------------------------------------------------------------------ robots.txt and pacing


def test_robots_rules_are_obeyed(site):
    site.page("/robots.txt", "User-agent: *\nDisallow: /private\n\nUser-agent: ael\nDisallow: /no-ael\n",
              content_type="text/plain")
    site.page("/ok", "fine", content_type="text/plain")
    site.page("/private/x", "p", content_type="text/plain")
    robots = web.Robots()
    assert get(site, "/ok", robots=robots)["text"] == "fine"
    with pytest.raises(PermissionDenied) as e:
        get(site, "/no-ael", robots=robots)
    assert e.value.type == "RobotsDisallowed"
    # a group naming the agent replaces the `*` group (RFC 9309), so /private is not closed to ael
    assert get(site, "/private/x", robots=robots)["text"] == "p"
    assert [p for p, _ in site.hits].count("/robots.txt") == 1  # cached
    site.page("/robots.txt", "User-agent: *\nDisallow: /private\n", content_type="text/plain")
    with pytest.raises(PermissionDenied, match="does not allow"):
        get(site, "/private/x")


@pytest.mark.parametrize("status,allowed", [(404, True), (410, True), (401, False), (403, False)])
def test_robots_status_codes(site, status, allowed):
    site.page("/robots.txt", "", status=status)
    site.page("/a", "x", content_type="text/plain")
    if allowed:
        assert get(site, "/a")["text"] == "x"
    else:
        with pytest.raises(PermissionDenied, match="robots.txt"):
            get(site, "/a")


def test_unreadable_robots_means_nothing_is_fetched(site):
    site.page("/robots.txt", "oops", status=500)
    site.page("/a", "x", content_type="text/plain")
    with pytest.raises(CapabilityError) as e:
        get(site, "/a")
    assert e.value.type == "RobotsUnavailable" and e.value.retryable
    assert "/a" not in [p for p, _ in site.hits]


def test_requests_to_a_host_are_spaced_and_crawl_delay_counts(site):
    site.page("/robots.txt", "User-agent: *\nCrawl-delay: 3\n", content_type="text/plain")
    site.page("/a", "x", content_type="text/plain")
    clock = Clock()
    pace = web.Pacer(clock, clock.sleep)
    config = web.WebConfig(allow_private=True, min_interval_ms=1000)
    robots = web.Robots()
    for _ in range(3):
        get(site, "/a", config=config, robots=robots, pace=pace)
    # robots.txt at t=0, the page 1 s later (min_interval), then 3 s apart (crawl delay)
    assert clock.slept == [1.0, 3.0, 3.0]


# ------------------------------------------------------------------ policy and workflows


def test_web_policy_section():
    p = Policy.from_dict({"permissions": {"web.fetch": ["example.com"]},
                          "web": {"user_agent": "my-bot/1 (ops@example.org)", "min_interval": "2s",
                                  "max_bytes": 1000, "allow_private": False}}, base="/")
    assert p.web.min_interval_ms == 2000 and p.web.user_agent.startswith("my-bot")
    assert "robots.txt obeyed" in p.describe()
    for bad in ({"min_interval": "soon"}, {"max_bytes": 0}, {"allow_private": "yes"}, {"robots": False},
                {"user_agent": "a\nb"}):
        with pytest.raises(PolicyError):
            Policy.from_dict({"web": bad}, base="/")


SRC = """
workflow read_page {
  input { url: String }
  permissions { web.fetch: [input.url] }
  step page { use web.fetch  url: input.url }
  output { title = page.title  text = page.text }
}
"""


def run_workflow(site, grants, path="/a"):
    result = check_source(SRC, REG)
    assert result.ok, [d.message for d in result.diagnostics.errors]
    doc = lower(result, SRC)
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    policy = Policy.from_dict({"permissions": {"web.fetch": grants},
                               "web": {"allow_private": True, "min_interval": "0s"}}, base="/", source="test")
    return Runtime(doc, b, RunOptions(policy=policy)).run_sync("read_page", {"url": site.url + path})


def test_workflow_fetch_under_the_policy(site):
    site.page("/a", "<title>T</title><p>hello</p>")
    r = run_workflow(site, [site.host])
    assert r.ok, r.error
    assert r.outputs == {"title": "T", "text": "hello"}
    r = run_workflow(site, ["example.com"])  # the workflow asks for the URL, the policy does not grant it
    assert r.error["type"] == "PermissionDenied" and site.hits.count(("/a", "ael-runtime/0.6")) == 1
