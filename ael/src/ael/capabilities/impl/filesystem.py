"""Local filesystem capabilities.

The runtime has already checked the path arguments against the granted scopes.
These implementations additionally re-check every file they discover (so a
symbolic link inside a granted directory cannot lead outside it), refuse to
replace existing files unless asked, write atomically (temp file + rename) and
create missing parent directories of a granted target.
Writes are idempotent: writing identical content again succeeds with
`created: false`.
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import tempfile
from datetime import datetime, timezone

from ...runtime.errors import CapabilityError


def _not_found(path: str, what: str = "file") -> CapabilityError:
    return CapabilityError(f"{what} not found: {path}", type="NotFound", retryable=False)


def _file_record(shown: str, real: str) -> dict:
    st = os.stat(real)
    name = os.path.basename(shown.rstrip(os.sep)) or shown
    ext = name.rsplit(".", 1)[1].lower() if "." in name.lstrip(".") else ""
    return {
        "path": shown,
        "name": name,
        "extension": ext,
        "size": st.st_size,
        "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds"),
    }


def scan(args: dict, ctx) -> list[dict]:
    root_shown = args["path"]
    root = ctx.resolve(root_shown)
    if not os.path.isdir(root):
        raise _not_found(root_shown, "directory")
    pattern, recursive, limit = args.get("pattern", "*"), args.get("recursive", False), args.get("limit", 1000)
    found: list[dict] = []
    outside = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        if not recursive:
            dirnames.clear()
        for name in sorted(filenames):
            if not fnmatch.fnmatch(name, pattern):
                continue
            full = os.path.join(dirpath, name)
            if not ctx.allowed("filesystem.read", full):  # e.g. a symlink pointing outside the grant
                outside += 1
                continue
            if not os.path.isfile(full):
                continue
            shown = os.path.join(root_shown, os.path.relpath(full, root))
            found.append(_file_record(shown, full))
            if len(found) >= limit:
                ctx.log(f"stopped after {limit} files (the scan's limit)", limit=limit)
                return found
    if outside:
        ctx.log(f"skipped {outside} entr{'y' if outside == 1 else 'ies'} that resolve outside the granted paths",
                skipped=outside)
    return found


def read(args: dict, ctx) -> dict:
    shown = args["path"]
    path = ctx.resolve(shown)
    if not os.path.isfile(path):
        raise _not_found(shown)
    limit = min(args.get("max_bytes", 10 * 1024 * 1024), ctx.limits.get("max_file_bytes", 10 * 1024 * 1024))
    size = os.path.getsize(path)
    if size > limit:
        raise CapabilityError(f"{shown} is {size} bytes, over the limit of {limit}", type="TooLarge",
                              retryable=False)
    try:
        with open(path, encoding=args.get("encoding", "utf-8")) as fh:
            content = fh.read()
    except UnicodeDecodeError as exc:
        raise CapabilityError(f"{shown} is not valid {args.get('encoding', 'utf-8')} text ({exc.reason})",
                              type="Encoding", retryable=False) from None
    except LookupError:
        raise CapabilityError(f"unknown encoding {args.get('encoding')!r}", type="InvalidArgument",
                              retryable=False) from None
    return {"path": shown, "content": content, "size": size}


def exists(args: dict, ctx) -> bool:
    return os.path.exists(ctx.resolve(args["path"]))


def stat(args: dict, ctx) -> dict:
    shown = args["path"]
    path = ctx.resolve(shown)
    if not os.path.exists(path):
        raise _not_found(shown)
    return _file_record(shown, path)


def _prepare_parent(path: str, shown: str, ctx) -> None:
    """Create missing parent directories. The target itself has passed the permission check, and
    granting a file implies the directories on the way to it."""
    parent = os.path.dirname(path)
    if os.path.isdir(parent):
        return
    if os.path.exists(parent):
        raise CapabilityError(f"cannot create {shown}: {os.path.dirname(shown) or parent} is not a directory",
                              type="InvalidArgument", retryable=False)
    os.makedirs(parent, exist_ok=True)
    ctx.log(f"created directory {os.path.dirname(shown) or parent}")


def _same_content(path: str, data: bytes) -> bool:
    if os.path.getsize(path) != len(data):
        return False
    with open(path, "rb") as fh:
        return fh.read() == data


def _atomic_write(path: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".ael-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write(args: dict, ctx) -> dict:
    shown = args["path"]
    path = ctx.resolve(shown)
    data = args["content"].encode("utf-8")
    if os.path.isdir(path):
        raise CapabilityError(f"{shown} is a directory", type="InvalidArgument", retryable=False)
    if os.path.exists(path):
        if _same_content(path, data):
            return {"path": shown, "bytes": len(data), "created": False}
        if not args.get("overwrite", False):
            raise CapabilityError(f"{shown} already exists with different content; pass overwrite: true to replace it",
                                  type="Exists", retryable=False)
    _prepare_parent(path, shown, ctx)
    existed = os.path.exists(path)
    _atomic_write(path, data)
    return {"path": shown, "bytes": len(data), "created": not existed}


def copy(args: dict, ctx) -> dict:
    src_shown, dst_shown = args["from"], args["to"]
    src, dst = ctx.resolve(src_shown), ctx.resolve(dst_shown)
    if not os.path.isfile(src):
        raise _not_found(src_shown)
    if os.path.isdir(dst):
        raise CapabilityError(f"{dst_shown} is a directory; give the full target file name", type="InvalidArgument",
                              retryable=False)
    with open(src, "rb") as fh:
        data = fh.read()
    if os.path.exists(dst):
        if _same_content(dst, data):
            return {"path": dst_shown, "bytes": len(data), "created": False}
        if not args.get("overwrite", False):
            raise CapabilityError(f"{dst_shown} already exists with different content; pass overwrite: true",
                                  type="Exists", retryable=False)
    _prepare_parent(dst, dst_shown, ctx)
    existed = os.path.exists(dst)
    _atomic_write(dst, data)
    shutil.copystat(src, dst)
    return {"path": dst_shown, "bytes": len(data), "created": not existed}


def delete(args: dict, ctx) -> bool:
    shown = args["path"]
    path = ctx.resolve(shown)
    if not os.path.lexists(path):
        return False  # already gone: deleting is idempotent
    if os.path.isdir(path) and not os.path.islink(path):
        raise CapabilityError(f"{shown} is a directory; filesystem.delete removes files only", type="InvalidArgument",
                              retryable=False)
    os.unlink(path)
    return True
