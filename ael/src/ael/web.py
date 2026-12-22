"""Fetching web pages politely and safely: `web.fetch`.

- **Permissions:** the URL, and every redirect target, must match a `web.fetch` grant (see ael.permissions).
- **robots.txt** is read for every host (RFC 9309) and obeyed for the AEL user agent:
  - 2xx: its rules apply;
  - 401 and 403: treated as "access restricted", so everything is refused;
  - other 4xx: no rules, so everything is allowed;
  - 5xx or unreachable: everything is refused until it can be read.
  It is cached for 24 hours. `Crawl-delay` is honoured.
- **Rate limit:** at least `web.min_interval` (default 1 s) between requests to the same host, from this process.
- **Private addresses** (loopback, private ranges, link-local, ...) are refused unless the policy sets
  `web.allow_private`. The address is resolved once, checked, and connected to directly, so a DNS answer
  cannot change between the check and the connection.
- Only GET, http and https; at most 5 redirects; the body is capped (`web.max_bytes`) and the result says
  when it was cut; text-like content only (HTML is converted to text). Proxy variables are ignored.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
import time
import urllib.robotparser
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from . import __version__
from .runtime.errors import CapabilityError, PermissionDenied

KEYS = {"user_agent", "min_interval", "timeout", "max_bytes", "allow_private"}
MAX_REDIRECTS = 5
USER_AGENT = "ael-runtime/" + ".".join(__version__.split(".")[:2])  # no contact details unless the policy adds them
ROBOTS_TTL_S = 24 * 3600
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml+xml", "application/javascript")


@dataclass(frozen=True)
class WebConfig:
    user_agent: str = USER_AGENT
    min_interval_ms: int = 1000
    timeout_ms: int = 20_000
    max_bytes: int = 2_000_000
    allow_private: bool = False

    @classmethod
    def from_dict(cls, data: dict, where: str, duration: Callable[[Any, str], int]) -> "WebConfig":
        if not isinstance(data, dict):
            raise ValueError(f"{where}: [web] must be a table")
        unknown = set(data) - KEYS
        if unknown:
            raise ValueError(f"{where}: unknown [web] keys {', '.join(sorted(unknown))}")
        out: dict[str, Any] = {}
        if "user_agent" in data:
            ua = data["user_agent"]
            if not isinstance(ua, str) or not ua.strip() or any(c in ua for c in "\r\n"):
                raise ValueError(f"{where}: web.user_agent must be a one-line string")
            out["user_agent"] = ua.strip()
        if "min_interval" in data:
            out["min_interval_ms"] = duration(data["min_interval"], "web.min_interval")
        if "timeout" in data:
            out["timeout_ms"] = duration(data["timeout"], "web.timeout")
        if "max_bytes" in data:
            if isinstance(data["max_bytes"], bool) or not isinstance(data["max_bytes"], int) or data["max_bytes"] < 1:
                raise ValueError(f"{where}: web.max_bytes must be a positive whole number")
            out["max_bytes"] = data["max_bytes"]
        if "allow_private" in data:
            if not isinstance(data["allow_private"], bool):
                raise ValueError(f"{where}: web.allow_private must be true or false")
            out["allow_private"] = data["allow_private"]
        return cls(**out)

    def describe(self) -> str:
        private = ", private addresses allowed" if self.allow_private else ""
        return (f"web: user agent {self.user_agent!r}, robots.txt obeyed, {self.min_interval_ms / 1000:g}s between "
                f"requests per host, at most {self.max_bytes} bytes{private}")


# ---------------------------------------------------------------- addresses and requests


def _origin(parts) -> tuple[str, str, int]:
    scheme = parts.scheme
    return scheme, (parts.hostname or "").lower(), parts.port or (443 if scheme == "https" else 80)


def resolve(host: str, port: int, allow_private: bool) -> str:
    """One address for `host`, after checking that none of its addresses is private (unless allowed)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise CapabilityError(f"cannot resolve {host}: {exc.strerror}", type="FetchFailed", retryable=True) from None
    addresses = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not allow_private and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                                  or ip.is_reserved or ip.is_unspecified):
            raise PermissionDenied(f"{host} resolves to {ip}, a private or local address; web.fetch refuses those "
                                   "unless the policy sets web.allow_private = true", type="PrivateAddressRefused")
        addresses.append(str(ip))
    if not addresses:
        raise CapabilityError(f"{host} has no address", type="FetchFailed", retryable=True)
    return addresses[0]


class _HTTP(http.client.HTTPConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self.ip = ip

    def connect(self):
        self.sock = socket.create_connection((self.ip, self.port), self.timeout)


class _HTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        sock = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def request(url: str, config: WebConfig, max_bytes: int) -> tuple[int, dict, bytes, bool]:
    """One GET, no redirects followed: (status, headers in lower case, body, truncated)."""
    parts = urlsplit(url)
    scheme, host, port = _origin(parts)
    ip = resolve(host, port, config.allow_private)
    conn_type = _HTTPS if scheme == "https" else _HTTP
    conn = conn_type(host, port, ip, config.timeout_ms / 1000)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    try:
        conn.request("GET", path, headers={"User-Agent": config.user_agent, "Accept-Encoding": "identity",
                                           "Accept": "text/html,text/plain,application/json,*/*;q=0.5"})
        resp = conn.getresponse()
        body = resp.read(max_bytes + 1)
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body[:max_bytes], len(body) > max_bytes
    except ssl.SSLError as exc:
        raise CapabilityError(f"TLS failed for {host}: {exc.reason or exc}", type="FetchFailed",
                              retryable=False) from None
    except (OSError, http.client.HTTPException) as exc:
        raise CapabilityError(f"cannot fetch {url}: {type(exc).__name__}: {exc}", type="FetchFailed",
                              retryable=True) from None
    finally:
        conn.close()


# ---------------------------------------------------------------- robots.txt and pacing


class Robots:
    """robots.txt per origin, cached; the rules decide for the configured user agent."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cache: dict[tuple, tuple[float, urllib.robotparser.RobotFileParser | str]] = {}

    def check(self, url: str, config: WebConfig, pace: "Pacer") -> float:
        """Raise unless robots.txt allows `url`; returns the crawl delay in seconds (0 if none)."""
        parts = urlsplit(url)
        origin = _origin(parts)
        with self.lock:
            entry = self.cache.get(origin)
        if entry is None or time.monotonic() - entry[0] > ROBOTS_TTL_S:
            entry = (time.monotonic(), self.load(origin, config, pace))
            with self.lock:
                self.cache[origin] = entry
        rules = entry[1]
        if isinstance(rules, str):  # "unreachable": nothing may be fetched for now
            raise CapabilityError(f"robots.txt of {origin[1]} could not be read ({rules}); nothing is fetched from "
                                  "a site whose rules are unknown", type="RobotsUnavailable", retryable=True)
        if not rules.can_fetch(config.user_agent, url):
            raise PermissionDenied(f"robots.txt of {origin[1]} does not allow {config.user_agent!r} to fetch {url}",
                                   type="RobotsDisallowed")
        delay = rules.crawl_delay(config.user_agent)
        return float(delay) if delay else 0.0

    def load(self, origin: tuple, config: WebConfig, pace: "Pacer"):
        scheme, host, port = origin
        default = 443 if scheme == "https" else 80
        url = f"{scheme}://{host}{'' if port == default else f':{port}'}/robots.txt"
        rules = urllib.robotparser.RobotFileParser(url)
        for _ in range(MAX_REDIRECTS + 1):
            pace.wait(url, config.min_interval_ms / 1000)
            try:
                status, headers, body, _ = request(url, config, 512 * 1024)
            except PermissionDenied:
                raise
            except CapabilityError as exc:
                return exc.message
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urljoin(url, headers["location"])
                continue
            break
        else:
            return "too many redirects"
        if 200 <= status < 300:
            rules.parse(body.decode("utf-8", "replace").splitlines())
        elif status in (401, 403):
            rules.disallow_all = True
        elif 400 <= status < 500:
            rules.allow_all = True
        else:
            return f"HTTP {status}"
        rules.modified()
        return rules

    def reset(self) -> None:
        with self.lock:
            self.cache.clear()


class Pacer:
    """At least `interval` seconds between requests to the same host, across threads of this process."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.lock = threading.Lock()
        self.next: dict[str, float] = {}
        self.clock, self.sleep = clock, sleep

    def wait(self, url: str, interval: float) -> float:
        host = (urlsplit(url).hostname or "").lower()
        with self.lock:  # reserve a slot, then sleep outside the lock
            now = self.clock()
            at = max(now, self.next.get(host, 0.0))
            self.next[host] = at + interval
        if at > now:
            self.sleep(at - now)
        return at - now

    def reset(self) -> None:
        with self.lock:
            self.next.clear()


ROBOTS = Robots()
PACER = Pacer()


# ---------------------------------------------------------------- content


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head"}
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "header", "footer", "nav",
             "main", "aside", "pre", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "dt", "dd", "figure"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title: list[str] = []
        self.skip = 0
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        elif tag in self.SKIP:
            self.skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        elif not self.skip:
            self.parts.append(data)


def html_text(html: str) -> tuple[str, str | None]:
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    text, blank = [], False
    for line in lines:
        if line:
            text.append(line)
            blank = False
        elif not blank and text:
            text.append("")
            blank = True
    title = " ".join("".join(parser.title).split()) or None
    return "\n".join(text).strip(), title


def _charset(content_type: str) -> str:
    for param in content_type.split(";")[1:]:
        key, _, value = param.strip().partition("=")
        if key.lower() == "charset" and value:
            return value.strip("\"'")
    return "utf-8"


# ---------------------------------------------------------------- fetch


def fetch(url: str, config: WebConfig, allowed: Callable[[str], bool], max_bytes: int | None = None,
          log: Callable[..., None] = lambda *a, **k: None, robots: Robots = ROBOTS, pace: Pacer = PACER) -> dict:
    limit = min(max_bytes or config.max_bytes, config.max_bytes)
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        parts = urlsplit(current)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise CapabilityError(f"web.fetch only fetches http and https URLs, not {current!r}",
                                  type="InputError", retryable=False)
        if not allowed(current):
            what = "redirects to" if hop else "needs"
            raise PermissionDenied(f"{url} {what} {current}, which no web.fetch grant covers" if hop else
                                   f"web.fetch needs a grant covering {current}")
        delay = robots.check(current, config, pace)
        waited = pace.wait(current, max(config.min_interval_ms / 1000, delay))
        status, headers, body, truncated = request(current, config, limit)
        log("fetched", url=current, status=status, bytes=len(body), waited_ms=round(waited * 1000))
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            current = urljoin(current, headers["location"])
            continue
        break
    else:
        raise CapabilityError(f"{url}: more than {MAX_REDIRECTS} redirects", type="FetchFailed", retryable=False)
    if not 200 <= status < 300:
        raise CapabilityError(f"{current} answered HTTP {status}", type="HTTPError",
                              retryable=status == 429 or status >= 500)
    content_type = headers.get("content-type", "application/octet-stream")
    mime = content_type.split(";")[0].strip().lower()
    if not (mime.startswith(TEXT_TYPES) or mime.endswith(("+json", "+xml"))):
        raise CapabilityError(f"{current} is {mime}; web.fetch returns text only", type="UnsupportedContent",
                              retryable=False)
    try:
        text = body.decode(_charset(content_type), "replace")
    except LookupError:
        text = body.decode("utf-8", "replace")
    title = None
    if mime in ("text/html", "application/xhtml+xml"):
        text, title = html_text(text)
    return {"url": url, "final_url": current, "status": status, "content_type": mime, "title": title,
            "text": text, "bytes": len(body), "truncated": truncated}
