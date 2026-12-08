#!/usr/bin/env python3
"""
Render the OTel Collector config from the Langfuse project registry.

    otel/projects.yaml                    (which projects exist, which env var holds each key)
  + otel/redaction.extra.json             (optional: a deployment's own log redaction rules, after the platform's)
  + otel/otel-collector-config.tmpl.yaml  (everything else)
  = otel/otel-collector-config.yaml       (GENERATED — committed so compose works out of the box)

Usage (from repo root):
    python scripts/gen-collector-config.py              # write the config
    python scripts/gen-collector-config.py --check      # exit 1 if the committed config is stale (CI)
    python scripts/gen-collector-config.py --list-env   # print the env vars the Collector needs

Requires PyYAML (pip install pyyaml).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "otel" / "projects.yaml"
TEMPLATE = ROOT / "otel" / "otel-collector-config.tmpl.yaml"
OUTPUT = ROOT / "otel" / "otel-collector-config.yaml"
# The platform's one log redaction rule set, shared with the SDK (docs/PLAN_request_logs_and_debug.md §2.2).
REDACTION_RULES = ROOT / "sdk" / "python" / "agentic_observability_sdk" / "redaction_rules.json"
# A deployment's own extra rules (ci/deploy.sh puts <folder>/redaction.extra.json here). Collector only: the SDK
# in each process keeps the platform's rules.
EXTRA_REDACTION = ROOT / "otel" / "redaction.extra.json"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
ROUTING_ID = "routing/langfuse_projects"
PROJECT_ATTR = "tl.project"
# The projects' feedback: blocks are checked with the feedback service's own rules (standard library only).
_spec = importlib.util.spec_from_file_location(
    "feedback_schema", ROOT / "services" / "feedback-api" / "feedback_api" / "schema.py")
feedback_schema = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(feedback_schema)


class RegistryError(ValueError):
    pass


def default_auth_env(slug: str) -> str:
    return "LANGFUSE_OTEL_AUTH_" + slug.upper().replace("-", "_")


def load_registry(text: str) -> dict:
    """Parse and validate the registry. Returns a normalised dict:
    {"default": slug, "projects": [{"slug", "auth_env", "endpoint"}, ...]}"""
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise RegistryError("registry must be a mapping")

    base_endpoint = data.get("langfuse_endpoint")
    projects_in = data.get("projects")
    default = data.get("default_project")

    if not isinstance(projects_in, dict) or not projects_in:
        raise RegistryError("`projects` must be a non-empty mapping of slug -> settings")

    projects: list[dict] = []
    seen_env: dict[str, str] = {}
    for slug, cfg in projects_in.items():
        cfg = cfg or {}
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            raise RegistryError(f"invalid project slug {slug!r}: must match {SLUG_RE.pattern}")
        if not isinstance(cfg, dict):
            raise RegistryError(f"project {slug!r}: settings must be a mapping")
        if "feedback" in cfg:
            try:
                feedback_schema.load(slug, cfg["feedback"])
            except feedback_schema.SchemaError as exc:
                raise RegistryError(str(exc)) from None
        auth_env = cfg.get("auth_env") or default_auth_env(slug)
        if not ENV_RE.match(auth_env):
            raise RegistryError(f"project {slug!r}: invalid auth_env {auth_env!r}")
        if auth_env in seen_env:
            raise RegistryError(
                f"projects {seen_env[auth_env]!r} and {slug!r} share auth_env {auth_env!r}"
            )
        seen_env[auth_env] = slug
        endpoint = cfg.get("endpoint") or base_endpoint
        if not endpoint:
            raise RegistryError(
                f"project {slug!r}: no endpoint (set `langfuse_endpoint` or a per-project `endpoint`)"
            )
        projects.append({"slug": slug, "auth_env": auth_env, "endpoint": endpoint})

    slugs = [p["slug"] for p in projects]
    if default is None:
        raise RegistryError("`default_project` is required")
    if default not in slugs:
        raise RegistryError(f"default_project {default!r} is not listed under `projects`")

    return {"default": default, "projects": projects}


def _ottl_string(text: str) -> str:
    """*text* as an OTTL string literal inside a single-quoted YAML scalar. Three layers, inside out: OTTL
    unescapes backslash and double quote; the Collector's config expansion turns "$$" into "$"; YAML doubles
    a single quote."""
    ottl = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + ottl.replace("$", "$$").replace("'", "''") + '"'


def redaction_statements(rules: dict) -> list[str]:
    """transform/log_redaction statements from the shared rule file: each pattern on the body and on every
    string attribute (extra fields, exception text), then attributes named like a secret deleted."""
    out: list[str] = []
    for rule in rules["patterns"]:
        regex, repl = _ottl_string(rule["regex"]), _ottl_string(rule["replacement"])
        out.append(f"          # {rule['name']}")
        out.append(f"          - 'replace_pattern(body, {regex}, {repl})'")
        out.append(f"          - 'replace_all_patterns(attributes, \"value\", {regex}, {repl})'")
    keys = _ottl_string(rules["sensitive_keys"]["regex"])
    out.append("          # attributes named like a secret (the SDK replaces their value; here they go)")
    out.append(f"          - 'delete_matching_keys(attributes, {keys})'")
    return out


def trace_redaction_statements(rules: dict) -> "tuple[list[str], list[str]]":
    """transform/trace_redaction statements from the same rules (platform 1.3.0): each pattern on every string
    attribute of a span (so LangFuse's input, output, metadata and status message, which it stores as
    attributes), on the span's own status message, and on every string attribute of its events (an exception's
    message and stack trace); then attributes named like a secret deleted. Returns (span, span event) lines."""
    span: list[str] = []
    event: list[str] = []
    for rule in rules["patterns"]:
        regex, repl = _ottl_string(rule["regex"]), _ottl_string(rule["replacement"])
        span.append(f"          # {rule['name']}")
        span.append(f"          - 'replace_all_patterns(attributes, \"value\", {regex}, {repl})'")
        span.append(f"          - 'replace_pattern(status.message, {regex}, {repl})'")
        event.append(f"          # {rule['name']}")
        event.append(f"          - 'replace_all_patterns(attributes, \"value\", {regex}, {repl})'")
    keys = _ottl_string(rules["sensitive_keys"]["regex"])
    span.append("          # attributes named like a secret")
    span.append(f"          - 'delete_matching_keys(attributes, {keys})'")
    event.append("          # attributes named like a secret")
    event.append(f"          - 'delete_matching_keys(attributes, {keys})'")
    return span, event


def load_redaction_rules() -> dict:
    return json.loads(REDACTION_RULES.read_text(encoding="utf-8"))


# What a JSON-encoded trace value can hold just before a rule's match. A rule must leave every one of them valid
# JSON: the Collector redacts the encoded text, and a replacement that splits an escape (\n, \", \\) breaks it.
JSON_PREFIXES = ("", " ", "x", "\n", "\t", "\r", '"', "\\", "/", "é", "\\n", '\\"')


def json_breakage(rules: dict, only: "set[str] | None" = None) -> list[str]:
    """Each rule example (of the rules named in *only*, else all) inside a JSON string after each of
    JSON_PREFIXES, run through every rule as encoded text: those that no longer parse, as 'rule: example'.
    Empty when the rules are safe on JSON-encoded trace values."""
    broken = []
    for rule in rules["patterns"]:
        if only is not None and rule["name"] not in only:
            continue
        examples = [before for before, _ in rule.get("must_change", [])] + list(rule.get("must_keep", []))
        for text in examples:
            for prefix in JSON_PREFIXES:
                try:
                    json.loads(redact(rules, json.dumps({"v": prefix + text})))
                except ValueError:
                    broken.append(f"{rule['name']}: {prefix + text!r}")
    return broken


def escape_misses(rules: dict, only: "set[str] | None" = None) -> list[str]:
    """Rules (of those named in *only*, else all) that miss a must_change example right after a newline in a
    JSON-encoded value, where the newline is the two characters \\n: the names. A rule starting with \\b does
    (no word boundary between n and the match). Not an error: such a rule corrupts nothing, it just leaves the
    match in trace values."""
    names = []
    for rule in rules["patterns"]:
        if only is not None and rule["name"] not in only:
            continue
        texts = []
        for before, _ in rule.get("must_change", []):
            # The newline right before each of the rule's matches, and before the whole example.
            texts += [before[:m.start()] + "\n" + before[m.start():] for m in re.finditer(rule["regex"], before)]
            texts.append("line\n" + before)
        if any(json.loads(redact(rules, json.dumps({"v": t})))["v"] != redact(rules, t) for t in texts):
            names.append(rule["name"])
    return names


# What RE2 (the Collector) doesn't run: lookaround and backreferences. Python's re would accept them, so the
# examples alone wouldn't catch it.
_NOT_RE2 = re.compile(r"\(\?<?[=!]|\\[1-9]|\(\?P=")
_KEY_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
# "$1" followed by a letter or _ : RE2 reads "$1sk" as the group named "1sk" (empty), Python as group 1 then
# "sk". The Collector then writes something else than the tests checked. Write "${1}sk".
AMBIGUOUS_GROUP = re.compile(r"\$[0-9]+[A-Za-z_]")


def _python_replacement(replacement: str) -> str:
    # As the SDK: the rule file uses RE2's "$1" or "${1}", Python's re wants "\g<1>".
    return re.sub(r"\$(?:\{(\d+)\}|(\d+))", lambda m: "\\g<" + (m.group(1) or m.group(2)) + ">",
                  replacement.replace("\\", "\\\\"))


def ambiguous_replacements(rules: dict) -> list[str]:
    """Rules whose replacement has a "$N" RE2 reads differently from Python ("$1sk"): their names."""
    return [p["name"] for p in rules["patterns"] if AMBIGUOUS_GROUP.search(p["replacement"])]


def redact(rules: dict, text: str) -> str:
    """*text* through every pattern in order, as the Collector runs them (Python's re; RE2 is checked by
    scripts/check_collector_redaction.py)."""
    for p in rules["patterns"]:
        text = re.sub(p["regex"], _python_replacement(p["replacement"]), text)
    return text


def merge_redaction(core: dict, extra: dict) -> dict:
    """A deployment's extra rules (redaction.extra.json) appended to the platform's: they run after them, and
    can't change or remove one. Each extra pattern brings examples, checked here with every rule in place.

        {"patterns": [{"name", "regex", "replacement", "must_change": [[before, after], ...], "must_keep": [...]}],
         "sensitive_keys": ["employee_id", ...]}     exact attribute names, any case, dropped like the core's
    """
    if not isinstance(extra, dict) or set(extra) - {"_about", "patterns", "sensitive_keys"}:
        raise RegistryError("redaction.extra.json: only 'patterns' and 'sensitive_keys' can be added")
    patterns, keys = extra.get("patterns", []), extra.get("sensitive_keys", [])
    if not isinstance(patterns, list) or not isinstance(keys, list) or not (patterns or keys):
        raise RegistryError("redaction.extra.json: 'patterns' and 'sensitive_keys' are lists, and one has entries")
    names = {p["name"] for p in core["patterns"]}
    for p in patterns:
        if not isinstance(p, dict) or set(p) - {"name", "regex", "replacement", "must_change", "must_keep", "_note"}:
            raise RegistryError(f"redaction.extra.json: a pattern has unknown fields: {p!r:.80}")
        name = p.get("name")
        if not isinstance(name, str) or not SLUG_RE.match(name) or name in names:
            raise RegistryError(f"redaction.extra.json: pattern name {name!r} is missing, not a slug, or taken")
        names.add(name)
        for field in ("regex", "replacement"):
            if not isinstance(p.get(field), str) or not p[field] and field == "regex":
                raise RegistryError(f"redaction.extra.json: {name}: '{field}' must be a string")
        if AMBIGUOUS_GROUP.search(p["replacement"]):
            raise RegistryError(f"redaction.extra.json: {name}: write ${{1}} before a letter or _ in the replacement "
                                "(the Collector reads $1x as a group named 1x)")
        if _NOT_RE2.search(p["regex"]):
            raise RegistryError(f"redaction.extra.json: {name}: lookaround and backreferences don't run in the Collector")
        try:
            re.compile(p["regex"])
        except re.error as exc:
            raise RegistryError(f"redaction.extra.json: {name}: {exc}") from None
        changes = p.get("must_change")
        if not (isinstance(changes, list) and changes and all(isinstance(c, list) and len(c) == 2 for c in changes)):
            raise RegistryError(f"redaction.extra.json: {name}: 'must_change' needs [before, after] examples")
        if not isinstance(p.get("must_keep", []), list):
            raise RegistryError(f"redaction.extra.json: {name}: 'must_keep' must be a list")
    for k in keys:
        if not isinstance(k, str) or not _KEY_NAME.match(k):
            raise RegistryError(f"redaction.extra.json: sensitive key {k!r} must be an exact name (letters, digits, _ . -)")

    core_keys = core["sensitive_keys"]["regex"]
    if keys:
        if not core_keys.startswith("(?i)"):
            raise RegistryError("the platform's sensitive_keys regex no longer starts with (?i)")
        core_keys = "(?i)(?:" + core_keys[4:] + ")|^(?:" + "|".join(re.escape(k) for k in keys) + ")$"
    merged = {**core, "patterns": core["patterns"] + [dict(p) for p in patterns],
              "sensitive_keys": {**core["sensitive_keys"], "regex": core_keys,
                                 "must_match": core["sensitive_keys"]["must_match"] + keys}}
    for p in patterns:                          # with every rule in place, as the Collector runs them
        for before, after in p["must_change"]:
            if redact(merged, before) != after:
                raise RegistryError(f"redaction.extra.json: {p['name']}: {before!r} becomes "
                                    f"{redact(merged, before)!r}, not {after!r}")
        for text in p.get("must_keep", []):
            if redact(merged, text) != text:
                raise RegistryError(f"redaction.extra.json: {p['name']}: {text!r} must stay as it is")
    # Since 1.3.0 the rules also run on traces, whose values are often JSON-encoded (redaction_rules.json, _about).
    broken = json_breakage(merged, only={p["name"] for p in patterns})
    if broken:
        raise RegistryError("redaction.extra.json: a rule breaks JSON-encoded trace values; start it with "
                            "(^|\\\\[bfnrt\"/]|[^A-Za-z0-9_\\\\]) kept as $1, and stop value classes at \\ and \": "
                            + "; ".join(broken[:3]))
    return merged


def _exporter_id(slug: str) -> str:
    return f"otlp_http/langfuse-{slug}"


def _pipeline_id(slug: str) -> str:
    return f"traces/langfuse-{slug}"


def render(registry: dict, template: str, redaction: "dict | None" = None) -> str:
    projects = registry["projects"]
    default = registry["default"]

    routing = [
        "  # Routes each resource's spans to its Langfuse project by `tl.project`.",
        "  # Missing / unknown project → default_pipelines (the default project).",
        f"  {ROUTING_ID}:",
        f"    default_pipelines: [{_pipeline_id(default)}]",
        "    error_mode: ignore",
        "    table:",
    ]
    for p in projects:
        routing += [
            "      - context: resource",
            f"        condition: attributes[\"{PROJECT_ATTR}\"] == \"{p['slug']}\"",
            f"        pipelines: [{_pipeline_id(p['slug'])}]",
        ]

    exporters: list[str] = []
    for p in projects:
        tag = " (default)" if p["slug"] == default else ""
        exporters += [
            f"  # project: {p['slug']}{tag}",
            f"  {_exporter_id(p['slug'])}:",
            f"    endpoint: {p['endpoint']}",
            "    headers:",
            f"      Authorization: \"Basic ${{env:{p['auth_env']}}}\"",
            # A LangFuse restart or outage: the batches wait on disk, also across a Collector restart. Without this
            # the Collector keeps them in memory and drops them after 5 minutes.
            "    sending_queue:",
            "      enabled: true",
            "      storage: file_storage/queue",
            "      queue_size: 1000",
            "    retry_on_failure:",
            "      enabled: true",
            "      initial_interval: 5s",
            "      max_interval: 30s",
            "      max_elapsed_time: 30m",
        ]

    pipelines: list[str] = []
    for p in projects:
        pipelines += [
            f"    {_pipeline_id(p['slug'])}:",
            f"      receivers: [{ROUTING_ID}]",
            f"      exporters: [{_exporter_id(p['slug'])}]",
        ]

    notice = (
        "#\n"
        "# ─────────────────────────────────────────────────────────────────────\n"
        "#  GENERATED FILE — do not edit by hand.\n"
        "#  Edit otel/otel-collector-config.tmpl.yaml and/or otel/projects.yaml, then run:\n"
        "#    python scripts/gen-collector-config.py\n"
        "# ─────────────────────────────────────────────────────────────────────"
    )

    rules = redaction or load_redaction_rules()
    span_statements, event_statements = trace_redaction_statements(rules)
    out = template
    for marker, lines in (
        ("@@GENERATED_NOTICE@@", notice),
        ("@@ROUTING_CONNECTOR@@", "\n".join(routing)),
        ("@@LANGFUSE_EXPORTERS@@", "\n".join(exporters)),
        ("@@PROJECT_PIPELINES@@", "\n".join(pipelines)),
        ("@@LOG_REDACTION_STATEMENTS@@", "\n".join(redaction_statements(rules))),
        ("@@TRACE_REDACTION_SPAN_STATEMENTS@@", "\n".join(span_statements)),
        ("@@TRACE_REDACTION_EVENT_STATEMENTS@@", "\n".join(event_statements)),
    ):
        if marker not in out:
            raise RegistryError(f"template is missing marker {marker}")
        out = out.replace(marker, lines)
    return out


def generate() -> tuple[dict, str]:
    registry = load_registry(REGISTRY.read_text(encoding="utf-8"))
    redaction = load_redaction_rules()
    if EXTRA_REDACTION.exists():
        extra = json.loads(EXTRA_REDACTION.read_text(encoding="utf-8"))
        redaction = merge_redaction(redaction, extra)
        for name in escape_misses(redaction, only={p["name"] for p in extra.get("patterns", [])}):
            print(f"WARNING: redaction.extra.json: {name} misses a match right after an escaped newline in a "
                  "trace value; start it with (^|\\\\[bfnrt\"/]|[^A-Za-z0-9_\\\\]) kept as $1, not \\b",
                  file=sys.stderr)
    ambiguous = ambiguous_replacements(redaction)
    if ambiguous:
        raise RegistryError(f"replacement of {', '.join(ambiguous)}: write ${{1}} before a letter or _ "
                            "(the Collector reads $1x as a group named 1x)")
    broken = json_breakage(redaction)                 # the platform's own rules too: they run on traces as well
    if broken:
        raise RegistryError("a redaction rule breaks JSON-encoded trace values: " + "; ".join(broken[:3]))
    return registry, render(registry, TEMPLATE.read_text(encoding="utf-8"), redaction)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail if the committed config is stale")
    mode.add_argument("--list-env", action="store_true", help="print required Collector env vars")
    args = ap.parse_args(argv)

    try:
        registry, rendered = generate()
    except (RegistryError, yaml.YAMLError, json.JSONDecodeError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.list_env:
        for p in registry["projects"]:
            tag = "  (default project)" if p["slug"] == registry["default"] else ""
            print(f"{p['auth_env']:<36} project={p['slug']}{tag}")
        return 0

    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != rendered:
            print(f"STALE: {OUTPUT.relative_to(ROOT)} does not match the registry/template.\n"
                  "Run: python scripts/gen-collector-config.py", file=sys.stderr)
            return 1
        print("OK: collector config is up to date.")
        return 0

    OUTPUT.write_text(rendered, encoding="utf-8")
    slugs = ", ".join(p["slug"] for p in registry["projects"])
    print(f"Wrote {OUTPUT.relative_to(ROOT)} — projects: {slugs} (default: {registry['default']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
