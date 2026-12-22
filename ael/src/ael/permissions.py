"""Effective permissions at run time.

A PermissionSet maps each scope to the resources it covers. Filesystem scopes
hold directories or files: a path is covered when it is, or lies under, one of
them. Paths are normalised with `os.path.realpath`, so `..` and symbolic links
cannot escape a granted directory. Other scopes hold plain strings, where `*`
covers everything.

Permissions only ever shrink: the policy grants the most, a workflow narrows
it, and a sub-workflow or agent narrows it again (intersection).
"""
from __future__ import annotations

import os
from typing import Iterable

ANY = "*"


def is_path_scope(scope: str) -> bool:
    return scope.split(".")[0] == "filesystem"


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
            else:
                out[scope] = sorted(set(mine) & set(theirs))
        return PermissionSet(out)

    def describe(self, scope: str) -> str:
        granted = self.grants.get(scope)
        return ", ".join(granted) if granted else "nothing"

    def to_dict(self) -> dict[str, list[str]]:
        return dict(sorted(self.grants.items()))
