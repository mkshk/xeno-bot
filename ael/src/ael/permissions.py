"""Effective permissions at run time.

A PermissionSet maps each scope to the resources it covers. Filesystem scopes
hold directories or files: a path is covered when it is, or lies under, one of
them. Paths are normalised with `os.path.realpath`, so `..` and symbolic links
cannot escape a granted directory. Web scopes (`web.*`) hold URL patterns:

    example.com                 that host, http or https, any path
    *.example.com               any subdomain of example.com (not example.com itself)
    https://example.com/docs    that scheme and host, and paths under /docs

Other scopes hold plain strings. In every scope, `*` covers everything.

Permissions only ever shrink: the policy grants the most, a workflow narrows
it, and a sub-workflow or agent narrows it again (intersection).
"""
from __future__ import annotations

import os
from typing import Iterable, NamedTuple
from urllib.parse import urlsplit

ANY = "*"


def is_path_scope(scope: str) -> bool:
    return scope.split(".")[0] == "filesystem"


def is_url_scope(scope: str) -> bool:
    return scope.split(".")[0] == "web"


class URLPattern(NamedTuple):
    scheme: str | None  # None: http or https
    host: str  # lower case; "*.example.com" for subdomains
    path: str  # prefix, "/" for any

    @classmethod
    def parse(cls, text: str) -> "URLPattern":
        text = text.strip()
        if "://" not in text:
            host, _, rest = text.partition("/")
            return cls(None, host.lower().rstrip("."), "/" + rest if rest else "/")
        parts = urlsplit(text)
        host = (parts.hostname or "").rstrip(".")
        if parts.port and parts.port != {"http": 80, "https": 443}.get(parts.scheme):
            host = f"{host}:{parts.port}"
        return cls(parts.scheme.lower(), host, parts.path or "/")

    def matches(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return False
        if parts.scheme not in ("http", "https") or (self.scheme and parts.scheme != self.scheme):
            return False
        host = (parts.hostname or "").rstrip(".")
        if port and port != {"http": 80, "https": 443}[parts.scheme]:
            host = f"{host}:{port}"
        if not _host_in(host, self.host):
            return False
        return _path_in(parts.path or "/", self.path)

    def covers(self, other: "URLPattern") -> bool:
        """Every URL `other` matches is matched by this pattern."""
        if self.scheme and other.scheme != self.scheme:
            return False
        if other.host.startswith("*."):  # a set of hosts: only a wildcard that contains all of them covers it
            hosts = self.host.startswith("*.") and other.host[1:].endswith(self.host[1:])
        else:
            hosts = _host_in(other.host, self.host)
        return hosts and _path_in(other.path, self.path)


def _host_in(host: str, pattern: str) -> bool:
    if pattern.startswith("*."):
        return host.endswith(pattern[1:]) and host != pattern[2:]
    return host == pattern


def _path_in(path: str, prefix: str) -> bool:
    if prefix in ("", "/"):
        return True
    prefix = prefix.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def normalize(path: str, base: str) -> str:
    path = os.path.expanduser(str(path))
    if not os.path.isabs(path):
        path = os.path.join(base, path)
    return os.path.realpath(path)


def within(path: str, root: str) -> bool:
    if root == os.sep:
        return True
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


class PermissionSet:
    def __init__(self, grants: dict[str, Iterable[str]] | None = None):
        self.grants: dict[str, list[str]] = {k: sorted(set(v)) for k, v in (grants or {}).items() if v}

    @classmethod
    def from_values(cls, raw: dict[str, Iterable[str]], base: str) -> "PermissionSet":
        """Grants written by people (policy file or workflow): normalise paths against `base`."""
        out: dict[str, list[str]] = {}
        for scope, values in raw.items():
            out[scope] = [v if (v == ANY or not is_path_scope(scope)) else normalize(v, base) for v in values]
        return cls(out)

    @classmethod
    def everything(cls, scopes: Iterable[str]) -> "PermissionSet":
        return cls({s: [os.sep if is_path_scope(s) else ANY] for s in scopes})

    def has(self, scope: str) -> bool:
        return bool(self.grants.get(scope))

    def allows(self, scope: str, resource: str | None, base: str) -> bool:
        granted = self.grants.get(scope, [])
        if not granted:
            return False
        if resource is None:
            return True
        if ANY in granted:
            return True
        if is_path_scope(scope):
            path = normalize(resource, base)
            return any(within(path, root) for root in granted)
        if is_url_scope(scope):
            return any(URLPattern.parse(g).matches(str(resource)) for g in granted)
        return str(resource) in granted

    def intersect(self, other: "PermissionSet") -> "PermissionSet":
        out: dict[str, list[str]] = {}
        for scope in set(self.grants) & set(other.grants):
            mine, theirs = self.grants[scope], other.grants[scope]
            if ANY in mine:
                out[scope] = list(theirs)
                continue
            if ANY in theirs:
                out[scope] = list(mine)
                continue
            if is_path_scope(scope):
                keep = set()
                for a in mine:
                    for b in theirs:
                        if within(a, b):
                            keep.add(a)
                        elif within(b, a):
                            keep.add(b)
                out[scope] = sorted(keep)
            elif is_url_scope(scope):
                keep = set()
                for a in mine:
                    for b in theirs:
                        pa, pb = URLPattern.parse(a), URLPattern.parse(b)
                        if pb.covers(pa):
                            keep.add(a)
                        elif pa.covers(pb):
                            keep.add(b)
                out[scope] = sorted(keep)
            else:
                out[scope] = sorted(set(mine) & set(theirs))
        return PermissionSet(out)

    def describe(self, scope: str) -> str:
        granted = self.grants.get(scope)
        return ", ".join(granted) if granted else "nothing"

    def to_dict(self) -> dict[str, list[str]]:
        return dict(sorted(self.grants.items()))
