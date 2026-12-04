"""A project's feedback schema: the optional ``feedback:`` block in otel/projects.yaml, and checks against it.

Standard library only: scripts/gen-collector-config.py loads this file to validate the registry.

    feedback:
      kinds:                       # omitted: DEFAULT_KINDS
        user_feedback: {type: boolean, reasons: ["Incomplete", ...], reason_score: feedback_reason}
        rating: {type: numeric, min: 1, max: 5}
        failed_step: {type: categorical, values: [query, retrieval, reading]}
      context_keys: [sources, cited]   # analysis facts an app may send; anything else is refused
"""

from __future__ import annotations

import re

NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
TYPES = ("boolean", "numeric", "categorical")
JUDGES = ("human", "agent", "evaluator", "ci", "outcome")
CONTEXT_TEXT = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")     # a code or an enum, never prose
TRACE = re.compile(r"^(?!0{32})[0-9a-f]{32}$")
IDENT = re.compile(r"^[\x21-\x7e]{1,200}$")               # printable, no spaces: opaque ids
COMMENT_MAX, CORRECTION_MAX, SOURCES_MAX = 2000, 4000, 20

DEFAULT_KINDS = {
    "user_feedback": {"type": "boolean", "reason_score": "feedback_reason",
                      "reasons": ["Wrong or inaccurate", "Incomplete", "Wrong or missing sources",
                                  "Didn't answer the question", "Too long or unclear"]},
    "rating": {"type": "numeric", "min": 1, "max": 5},
}


class SchemaError(ValueError):
    """The registry's feedback: block is wrong (a deploy-time mistake)."""


class Invalid(ValueError):
    """A request doesn't fit the project's schema (422)."""


def _strings(value, what, limit=100):
    if (not isinstance(value, list) or not value or len({str(v) for v in value}) != len(value)
            or not all(isinstance(v, str) and 0 < len(v) <= limit for v in value)):
        raise SchemaError(f"{what} must be a non-empty list of different strings (at most {limit} characters)")
    return list(value)


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) < 1e12


def load(slug: str, block) -> dict:
    """The validated schema of one project: {"kinds": {...}, "context_keys": [...]}."""
    block = {} if block is None else block
    if not isinstance(block, dict) or set(block) - {"kinds", "context_keys"}:
        raise SchemaError(f"project {slug!r}: feedback must be a mapping with only kinds and context_keys")
    raw = block.get("kinds") if block.get("kinds") is not None else DEFAULT_KINDS
    if not isinstance(raw, dict) or not raw:
        raise SchemaError(f"project {slug!r}: feedback.kinds must be a non-empty mapping")
    kinds, scores = {}, set()
    extra = {"numeric": {"min", "max"}, "categorical": {"values"}, "boolean": set()}
    for name, k in raw.items():
        where = f"project {slug!r}: feedback kind {name!r}"
        if not isinstance(name, str) or not NAME.match(name):
            raise SchemaError(f"{where}: names match {NAME.pattern}")
        if not isinstance(k, dict) or k.get("type") not in TYPES:
            raise SchemaError(f"{where}: type must be one of {', '.join(TYPES)}")
        unknown = set(k) - {"type", "reasons", "reason_score"} - extra[k["type"]]
        if unknown:
            raise SchemaError(f"{where}: unknown settings {sorted(map(str, unknown))}")
        out = {"type": k["type"], "reasons": _strings(k["reasons"], f"{where}: reasons") if "reasons" in k else []}
        if k["type"] == "categorical":
            out["values"] = _strings(k.get("values"), f"{where}: values")
        if k["type"] == "numeric":
            out["min"], out["max"] = k.get("min"), k.get("max")
            given = [v for v in (out["min"], out["max"]) if v is not None]
            if not all(map(_number, given)) or (len(given) == 2 and given[0] >= given[1]):
                raise SchemaError(f"{where}: min and max must be numbers, min below max")
        out["reason_score"] = k.get("reason_score", name + "_reason")
        for score in [name] + ([out["reason_score"]] if out["reasons"] else []):
            if not isinstance(score, str) or not NAME.match(score) or score in scores:
                raise SchemaError(f"{where}: LangFuse score name {score!r} is invalid or used twice")
            scores.add(score)
        kinds[name] = out
    keys = block.get("context_keys") or []
    if not isinstance(keys, list) or not all(isinstance(x, str) and NAME.match(x) for x in keys):
        raise SchemaError(f"project {slug!r}: feedback.context_keys must be a list of names")
    return {"kinds": kinds, "context_keys": list(keys)}


def _text(value, what, limit):
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value:
        raise Invalid(f"{what} must be text")
    value = value.strip()
    if len(value) > limit:
        raise Invalid(f"{what} is over {limit} characters")
    return value or None


def check_identity(schema: dict, body: dict) -> dict:
    """What a feedback is about and whose it is: kind, judge_kind, judge_id, trace_id, observation_id, session_id."""
    kind = body.get("kind")
    if not isinstance(kind, str) or kind not in schema["kinds"]:
        raise Invalid(f"kind must be one of {', '.join(schema['kinds'])}")
    judge = body.get("judge")
    if (not isinstance(judge, dict) or judge.get("kind") not in JUDGES or not isinstance(judge.get("id"), str)
            or not IDENT.match(judge["id"])):
        raise Invalid(f"judge needs a kind ({', '.join(JUDGES)}) and an opaque id without spaces")
    t = body.get("target")
    shapes = ({"trace_id"}, {"trace_id", "observation_id"}, {"session_id"})
    if not isinstance(t, dict) or set(t) not in shapes or not all(isinstance(v, str) and IDENT.match(v) for v in t.values()):
        raise Invalid("target must be {trace_id}, {trace_id, observation_id} or {session_id}")
    if "trace_id" in t and not TRACE.match(t["trace_id"]):
        raise Invalid("trace_id must be 32 lowercase hex characters")
    return {"kind": kind, "judge_kind": judge["kind"], "judge_id": judge["id"], "trace_id": t.get("trace_id", ""),
            "observation_id": t.get("observation_id", ""), "session_id": t.get("session_id", "")}


FIELDS = {"target", "kind", "value", "reasons", "comment", "correction", "expected_sources", "judge", "context",
          "environment"}


def check(schema: dict, body: dict) -> "tuple[dict, dict]":
    """(identity, content) of a valid feedback, or Invalid with a message the caller can act on."""
    if set(body) - FIELDS:
        raise Invalid(f"unknown fields: {', '.join(sorted(map(str, set(body) - FIELDS)))}"[:300])
    ident = check_identity(schema, body)
    k, value = schema["kinds"][ident["kind"]], body.get("value")
    if k["type"] == "boolean" and not isinstance(value, bool):
        raise Invalid("value must be true or false")
    if k["type"] == "numeric":
        if not _number(value):
            raise Invalid("value must be a number")
        if (k["min"] is not None and value < k["min"]) or (k["max"] is not None and value > k["max"]):
            raise Invalid(f"value must be from {k['min']} to {k['max']}")
    if k["type"] == "categorical" and value not in k["values"]:
        raise Invalid(f"value must be one of {', '.join(k['values'])}")
    reasons = body.get("reasons") or []
    if not isinstance(reasons, list) or any(r not in k["reasons"] for r in reasons):
        raise Invalid(f"reasons must be from: {', '.join(k['reasons']) or '(this kind has none)'}")
    sources = body.get("expected_sources") or []
    if (not isinstance(sources, list) or len(sources) > SOURCES_MAX
            or not all(isinstance(s, str) and IDENT.match(s) for s in sources)):
        raise Invalid(f"expected_sources must be at most {SOURCES_MAX} ids without spaces")
    context = body.get("context") or {}
    if not isinstance(context, dict) or set(context) - set(schema["context_keys"]):
        raise Invalid(f"context may hold only: {', '.join(schema['context_keys']) or '(nothing for this project)'}")
    for key, v in context.items():
        if not (isinstance(v, bool) or _number(v) or (isinstance(v, str) and CONTEXT_TEXT.match(v))):
            raise Invalid(f"context {key} must be a number, true/false or a short code, never free text")
    env = body.get("environment")
    if env is not None and not (isinstance(env, str) and re.match(r"^(?!langfuse)[a-z0-9_-]{1,40}$", env)):
        raise Invalid("environment must be a short lowercase name")
    return ident, {"value": value, "reasons": list(dict.fromkeys(reasons)), "expected_sources": sources,
                   "comment": _text(body.get("comment"), "comment", COMMENT_MAX),
                   "correction": _text(body.get("correction"), "correction", CORRECTION_MAX),
                   "context": context, "environment": env}
