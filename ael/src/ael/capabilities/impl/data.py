"""Pure data capabilities: deterministic, no I/O, no permissions needed."""
from __future__ import annotations

import hashlib
import json

from ...runtime.errors import CapabilityError

ALGORITHMS = {"sha256", "sha1", "sha512", "md5", "blake2b"}


def hash(args: dict, ctx) -> list[str]:  # noqa: A001 - capability name
    algorithm = args.get("algorithm", "sha256")
    if algorithm not in ALGORITHMS:
        raise CapabilityError(f"unsupported hash algorithm {algorithm!r}; use one of {', '.join(sorted(ALGORITHMS))}",
                              type="InvalidArgument", retryable=False)
    return [hashlib.new(algorithm, str(v).encode("utf-8")).hexdigest() for v in args["values"]]


def parse_json(args: dict, ctx):
    try:
        return json.loads(args["text"])
    except json.JSONDecodeError as exc:
        raise CapabilityError(f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}",
                              type="InvalidJSON", retryable=False) from None


def to_json(args: dict, ctx) -> str:
    indent = args.get("indent", 2)
    return json.dumps(args["value"], indent=indent if indent and indent > 0 else None, ensure_ascii=False)
