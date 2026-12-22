"""vector.rank: rank vectors by cosine similarity to a query. Pure and deterministic (ties keep index order)."""
from __future__ import annotations

import math

from ...runtime.errors import CapabilityError


def rank(args: dict, ctx) -> list[dict]:
    query, vectors = args["query"], args["vectors"]
    top_k, min_score = args.get("top_k", 5), args.get("min_score")
    if top_k < 1:
        raise CapabilityError("top_k must be at least 1", type="InvalidArgument", retryable=False)
    qn = math.sqrt(sum(x * x for x in query))
    scored = []
    for i, vec in enumerate(vectors):
        if len(vec) != len(query):
            raise CapabilityError(f"vector {i} has {len(vec)} dimensions, the query {len(query)}",
                                  type="DimensionMismatch", retryable=False)
        vn = math.sqrt(sum(x * x for x in vec))
        score = sum(a * b for a, b in zip(query, vec)) / (qn * vn) if qn and vn else 0.0
        if min_score is None or score >= min_score:
            scored.append((-round(score, 12), i, score))
    scored.sort()
    return [{"index": i, "score": round(score, 6)} for _, i, score in scored[:top_k]]
