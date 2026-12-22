"""Model-backed capabilities: llm.generate, llm.classify, llm.embed and data.extract.

Models are named by role; the policy's [models] section maps roles to models
and servers. Decoding is greedy (temperature 0) with a fixed seed, plus the
attempt number so a retry can differ. Structured outputs are constrained by a
JSON Schema on the server and validated again here: a reply that does not fit
is a retryable `ModelOutputInvalid`, never passed on. Every result is recorded
in the run's checkpoints, so resume and replay do not call the model again.
"""
from __future__ import annotations

import json
from typing import Any

from ...models import client
from ...models.schema import check, fit, record_schema
from ...runtime.errors import CapabilityError

EXTRACT_SYSTEM = ("You extract structured data from the text the user gives you. Reply with JSON that matches the "
                  "schema. Use only information stated in the text; for an optional field the text does not "
                  "give, use null. Do not guess required values: if the text does not contain them, still reply "
                  "with your best reading of the text.")
CLASSIFY_SYSTEM = "You classify the text the user gives you. Reply with JSON: the single best label from the list."


def _setup(ctx, role_name: str, texts: list[str]):
    config = getattr(ctx, "models", None)
    if config is None:
        raise CapabilityError(f"{ctx.capability} needs a model, and the policy configures none: add a [models] "
                              "section to ael.toml (see docs/MODELS.md)", type="ModelUnavailable", retryable=False)
    role = config.role(role_name)
    size = sum(len(t) for t in texts)
    if size > role.max_input_chars:
        raise CapabilityError(f"the input is {size} characters; role {role.name} accepts at most "
                              f"{role.max_input_chars} (models.max_input_chars). It is not truncated silently: "
                              "split the input, or raise the limit if the model's context allows",
                              type="InputTooLong", retryable=False)
    return config, role


def _seed(config, ctx) -> int:
    return config.seed + max(0, getattr(ctx, "attempt", 1) - 1)


def _log(ctx, reply, role) -> None:
    ctx.log("model call", role=role.name, model=reply.model, input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens)


def _decode(reply, ctx) -> Any:
    if not reply.finished:
        raise CapabilityError("the model's reply was cut off by its token limit", type="ModelOutputInvalid",
                              retryable=False)
    try:
        return json.loads(reply.text)
    except ValueError:
        raise CapabilityError(f"the model did not reply with JSON: {reply.text[:200]!r}", type="ModelOutputInvalid",
                              retryable=True) from None


def generate(args: dict, ctx) -> dict:
    prompt, system = args["prompt"], args.get("system")
    config, role = _setup(ctx, args.get("role") or "default", [prompt, system or ""])
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    think = args.get("think")
    if think is None:  # reasoning is opt-in: the step, else the role, else off
        think = False if role.think is None else role.think
    reply = client.chat(role, messages, allow_remote=config.allow_remote, max_tokens=args.get("max_tokens"),
                        temperature=float(args.get("temperature") or 0.0), seed=_seed(config, ctx), think=think)
    _log(ctx, reply, role)
    if not reply.text.strip() and not reply.finished:
        spent = " on reasoning" if reply.thinking else ""
        raise CapabilityError(f"the model spent its whole budget of {args.get('max_tokens')} tokens{spent} "
                              "without answering: raise max_tokens" + (", or set think: false" if spent else ""),
                              type="ModelOutputInvalid", retryable=False)
    return {"text": reply.text, "model": reply.model, "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens, "finished": reply.finished}


def classify(args: dict, ctx) -> dict:
    text, labels = args["text"], args["labels"]
    if not labels or len(set(labels)) != len(labels):
        raise CapabilityError("labels must be a non-empty list without repeats", type="InvalidArgument",
                              retryable=False)
    instructions = args.get("instructions")
    config, role = _setup(ctx, args.get("role") or "default", [text, instructions or ""])
    system = CLASSIFY_SYSTEM + f"\nLabels: {json.dumps(labels, ensure_ascii=False)}"
    if instructions:
        system += f"\n{instructions}"
    schema = {"type": "object", "properties": {"label": {"type": "string", "enum": labels}}, "required": ["label"],
              "additionalProperties": False}
    reply = client.chat(role, [{"role": "system", "content": system}, {"role": "user", "content": text}],
                        allow_remote=config.allow_remote, schema=schema, max_tokens=args.get("max_tokens") or 256,
                        seed=_seed(config, ctx), think=False if role.think is None else role.think)
    _log(ctx, reply, role)
    value = _decode(reply, ctx)
    label = value.get("label") if isinstance(value, dict) else None
    if label not in labels:
        raise CapabilityError(f"the model answered {label!r}, which is not one of the labels",
                              type="ModelOutputInvalid", retryable=True)
    return {"label": label, "model": reply.model}


def embed(args: dict, ctx) -> dict:
    texts = args["texts"]
    config, role = _setup(ctx, args.get("role") or "embed", texts)
    if not texts:
        return {"vectors": [], "model": role.model, "dimensions": 0}
    vectors, model, used = client.embed(role, texts, allow_remote=config.allow_remote)
    dims = {len(v) for v in vectors}
    if len(dims) != 1:
        raise CapabilityError("the embeddings have different lengths", type="ModelError", retryable=True)
    ctx.log("model call", role=role.name, model=model, input_tokens=used, texts=len(texts))
    return {"vectors": vectors, "model": model, "dimensions": dims.pop()}


def extract(args: dict, ctx) -> dict:
    """data.extract: a record matching the schema argument, from text."""
    text, schema_value, instructions = args["text"], args["schema"], args.get("instructions")
    config, role = _setup(ctx, args.get("role") or "default", [text, instructions or ""])
    types = schema_value.get("types", {})
    entry = {k: schema_value[k] for k in ("fields", "defaults", "descriptions") if k in schema_value}
    target = {"fields": entry["fields"]}
    all_types = {**types, "$target": entry}
    system = EXTRACT_SYSTEM + (f"\n{instructions}" if instructions else "")
    reply = client.chat(role, [{"role": "system", "content": system}, {"role": "user", "content": text}],
                        allow_remote=config.allow_remote, schema=record_schema(entry, types),
                        max_tokens=args.get("max_tokens") or 2048, seed=_seed(config, ctx),
                        think=False if role.think is None else role.think)
    _log(ctx, reply, role)
    value = fit(_decode(reply, ctx), {"record": "$target"}, all_types)
    problem = check(value, target, types)
    if problem:
        raise CapabilityError(f"the model's reply does not fit schema {schema_value.get('name')}: {problem}",
                              type="ModelOutputInvalid", retryable=True)
    return value


__all__ = ["generate", "classify", "embed", "extract"]
