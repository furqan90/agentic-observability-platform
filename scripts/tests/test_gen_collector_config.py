"""Tests for scripts/gen-collector-config.py.

Run from repo root:  pytest scripts/tests
"""

import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("gencfg", ROOT / "scripts" / "gen-collector-config.py")
gencfg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gencfg)

TEMPLATE = (ROOT / "otel" / "otel-collector-config.tmpl.yaml").read_text(encoding="utf-8")

MULTI = """
langfuse_endpoint: http://langfuse-web:3000/api/public/otel
default_project: agents
projects:
  agents:
    auth_env: LANGFUSE_OTEL_AUTH
  team-a:
  client-acme:
    endpoint: https://other-langfuse.example.com/api/public/otel
"""


def _render(text: str) -> dict:
    return yaml.safe_load(gencfg.render(gencfg.load_registry(text), TEMPLATE))


def _all_pipeline_components(cfg: dict) -> set[str]:
    used = set()
    for p in cfg["service"]["pipelines"].values():
        for k in ("receivers", "processors", "exporters"):
            used.update(p.get(k, []))
    return used


def test_committed_config_is_up_to_date():
    assert gencfg.main(["--check"]) == 0


def test_every_projects_traces_wait_on_disk_while_langfuse_is_down():
    cfg = _render(MULTI)
    for name, exp in cfg["exporters"].items():
        if name.startswith("otlp_http/"):                    # LangFuse's and Loki's
            assert exp["sending_queue"]["storage"] == "file_storage/queue" in cfg["service"]["extensions"], name
            assert exp["retry_on_failure"]["max_elapsed_time"] == "30m", name


def test_every_project_gets_exporter_route_and_pipeline():
    cfg = _render(MULTI)
    routing = cfg["connectors"]["routing/langfuse_projects"]
    routes = {r["condition"]: r["pipelines"] for r in routing["table"]}
    for slug in ("agents", "team-a", "client-acme"):
        assert routes[f'attributes["tl.project"] == "{slug}"'] == [f"traces/langfuse-{slug}"]
        pipe = cfg["service"]["pipelines"][f"traces/langfuse-{slug}"]
        assert pipe["receivers"] == ["routing/langfuse_projects"]
        assert pipe["exporters"] == [f"otlp_http/langfuse-{slug}"]
        assert f"otlp_http/langfuse-{slug}" in cfg["exporters"]
    assert all(r["context"] == "resource" for r in routing["table"])


def test_unknown_and_missing_project_go_to_default():
    routing = _render(MULTI)["connectors"]["routing/langfuse_projects"]
    assert routing["default_pipelines"] == ["traces/langfuse-agents"]


def test_auth_env_defaults_and_overrides():
    exp = _render(MULTI)["exporters"]
    assert exp["otlp_http/langfuse-agents"]["headers"]["Authorization"] == "Basic ${env:LANGFUSE_OTEL_AUTH}"
    assert exp["otlp_http/langfuse-team-a"]["headers"]["Authorization"] == "Basic ${env:LANGFUSE_OTEL_AUTH_TEAM_A}"
    assert (exp["otlp_http/langfuse-client-acme"]["headers"]["Authorization"]
            == "Basic ${env:LANGFUSE_OTEL_AUTH_CLIENT_ACME}")


def test_per_project_endpoint_override():
    exp = _render(MULTI)["exporters"]
    assert exp["otlp_http/langfuse-team-a"]["endpoint"] == "http://langfuse-web:3000/api/public/otel"
    assert exp["otlp_http/langfuse-client-acme"]["endpoint"] == "https://other-langfuse.example.com/api/public/otel"


def test_ingest_pipeline_fans_out_to_routing_and_spanmetrics():
    cfg = _render(MULTI)
    p = cfg["service"]["pipelines"]["traces/in"]
    assert p["receivers"] == ["otlp"]
    assert p["exporters"] == ["routing/langfuse_projects", "span_metrics"]
    procs = p["processors"]
    # Ingress project pin reads request metadata, which batch drops → must precede batch.
    assert procs.index("resource/project_from_ingress") < procs.index("batch")
    # PII redaction must run before anything leaves the ingest pipeline.
    assert procs.index("attributes/redaction") < procs.index("batch")
    pin = cfg["processors"]["resource/project_from_ingress"]["attributes"][0]
    assert pin == {"key": "tl.project", "from_context": "metadata.x-langfuse-project", "action": "upsert"}
    for proto in ("grpc", "http"):
        assert cfg["receivers"]["otlp"]["protocols"][proto]["include_metadata"] is True
    assert "tl.project" in [d["name"] for d in cfg["connectors"]["span_metrics"]["dimensions"]]


def test_every_component_referenced_is_defined_and_vice_versa():
    cfg = _render(MULTI)
    defined = set()
    for section in ("receivers", "processors", "exporters", "connectors"):
        defined.update(cfg.get(section, {}).keys())
    used = _all_pipeline_components(cfg)
    assert used <= defined, f"undefined: {used - defined}"
    assert defined <= used, f"unused: {defined - used}"


@pytest.mark.parametrize("text, msg", [
    ("default_project: a\nprojects: {}\nlangfuse_endpoint: x", "non-empty"),
    ("langfuse_endpoint: x\nprojects:\n  a: {}\n", "default_project"),
    ("langfuse_endpoint: x\ndefault_project: b\nprojects:\n  a: {}\n", "not listed"),
    ("langfuse_endpoint: x\ndefault_project: A\nprojects:\n  A: {}\n", "invalid project slug"),
    ("default_project: a\nprojects:\n  a: {}\n", "no endpoint"),
    ("langfuse_endpoint: x\ndefault_project: a\nprojects:\n  a: {auth_env: X}\n  b: {auth_env: X}\n",
     "share auth_env"),
    ("langfuse_endpoint: x\ndefault_project: a\nprojects:\n  a: {auth_env: 'bad-env'}\n", "invalid auth_env"),
])
def test_registry_validation(text, msg):
    with pytest.raises(gencfg.RegistryError, match=msg):
        gencfg.load_registry(text)


# ── Log redaction: generated from the SDK's rule file (docs/PLAN_request_logs_and_debug.md §2.2) ──────────


def _redaction_statements() -> list[str]:
    cfg = _render(MULTI)
    return cfg["processors"]["transform/log_redaction"]["log_statements"][0]["statements"]


def test_every_rule_is_applied_to_the_body_and_to_every_attribute():
    rules = gencfg.load_redaction_rules()
    statements = _redaction_statements()
    for rule in rules["patterns"]:
        regex = rule["regex"].replace("$", "$$")
        assert any(s.startswith("replace_pattern(body, ") and regex in s.replace("\\\\", "\\").replace('\\"', '"')
                   for s in statements), rule["name"]
        assert any(s.startswith('replace_all_patterns(attributes, "value", ') and
                   regex in s.replace("\\\\", "\\").replace('\\"', '"') for s in statements), rule["name"]
    assert sum(s.startswith("replace_pattern(body, ") for s in statements) == len(rules["patterns"])
    assert statements[-1].startswith("delete_matching_keys(attributes, ")


def test_the_rules_run_in_the_file_order():
    names = [r["name"] for r in gencfg.load_redaction_rules()["patterns"]]
    text = gencfg.render(gencfg.load_registry(MULTI), TEMPLATE)
    positions = [text.index(f"# {n}\n") for n in names]
    assert positions == sorted(positions)


def test_escaping_survives_yaml_quotes_and_config_expansion():
    """A rule with every awkward character: backslash, both quotes, and $ (config expansion)."""
    rules = {"patterns": [{"name": "awkward", "regex": r"a\s" + "\"b'c$", "replacement": "$1x\""}],
             "sensitive_keys": {"regex": "^k$"}}
    text = gencfg.render(gencfg.load_registry(MULTI), TEMPLATE, redaction=rules)
    st = yaml.safe_load(text)["processors"]["transform/log_redaction"]["log_statements"][0]["statements"]
    # The statement as YAML hands it to the Collector: OTTL escapes (\\ and \"), and "$$" for config expansion.
    assert st[0] == r'''replace_pattern(body, "a\\s\"b'c$$", "$$1x\"")'''
    assert st[-1] == 'delete_matching_keys(attributes, "^k$$")'


def test_each_redaction_processor_runs_on_its_own_signal():
    cfg = _render(MULTI)
    for name, pipeline in cfg["service"]["pipelines"].items():
        processors = pipeline.get("processors", [])
        assert ("transform/log_redaction" in processors) == name.startswith("logs"), name
        assert ("transform/trace_redaction" in processors) == (name == "traces/in"), name


# ── Trace redaction (platform 1.3.0): the same rules on spans ───────────────────────────────────────────────


def _trace_statements(cfg: dict) -> "tuple[list[str], list[str]]":
    groups = {g["context"]: g["statements"] for g in cfg["processors"]["transform/trace_redaction"]["trace_statements"]}
    return groups["span"], groups["spanevent"]


def _carries(statement: str, regex: str) -> bool:
    return regex.replace("$", "$$") in statement.replace("\\\\", "\\").replace('\\"', '"')


def test_every_rule_runs_on_span_attributes_the_status_message_and_event_attributes():
    rules = gencfg.load_redaction_rules()
    span, event = _trace_statements(_render(MULTI))
    for rule in rules["patterns"]:
        assert any(s.startswith('replace_all_patterns(attributes, "value", ') and _carries(s, rule["regex"])
                   for s in span), rule["name"]
        assert any(s.startswith("replace_pattern(status.message, ") and _carries(s, rule["regex"])
                   for s in span), rule["name"]
        assert any(s.startswith('replace_all_patterns(attributes, "value", ') and _carries(s, rule["regex"])
                   for s in event), rule["name"]
    assert span[-1].startswith("delete_matching_keys(attributes, ")
    assert event[-1].startswith("delete_matching_keys(attributes, ")


def test_trace_redaction_runs_before_anything_leaves_the_ingest_pipeline():
    procs = _render(MULTI)["service"]["pipelines"]["traces/in"]["processors"]
    assert procs.index("attributes/redaction") < procs.index("transform/trace_redaction") < procs.index("batch")
    assert procs.index("resource/project_from_ingress") < procs.index("transform/trace_redaction")


def test_a_deployments_extra_rule_reaches_traces_too():
    merged = gencfg.merge_redaction(gencfg.load_redaction_rules(), EXTRA)
    span, event = _trace_statements(yaml.safe_load(gencfg.render(gencfg.load_registry(MULTI), TEMPLATE,
                                                                  redaction=merged)))
    assert any("EMP-" in s for s in span) and any("EMP-" in s for s in event)
    assert "employee_id" in span[-1]


def test_the_platforms_rules_keep_json_encoded_values_valid():
    """Trace values are often JSON-encoded text. Every example, after every awkward character (an escaped
    newline, quote or backslash, a \\u escape), redacted as encoded text must still parse."""
    assert gencfg.json_breakage(gencfg.load_redaction_rules()) == []


def test_the_platforms_rules_find_the_same_matches_after_an_escaped_newline():
    """A key or address at the start of a line of a JSON-encoded prompt is as redacted as anywhere else.
    secret_field is the exception by design: it matches JSON fields, which an encoded value holds escaped."""
    assert gencfg.escape_misses(gencfg.load_redaction_rules()) == ["secret_field"]


@pytest.mark.parametrize("prefix", ["\n", "\t", '"', "/", " "])
def test_redacting_the_encoded_text_gives_the_redacted_text(prefix):
    import json
    rules = gencfg.load_redaction_rules()
    for rule in rules["patterns"]:
        if rule["name"] == "secret_field":
            continue
        for before, after in rule["must_change"]:
            encoded = json.dumps({"v": "x" + prefix + before})
            assert json.loads(gencfg.redact(rules, encoded))["v"] == gencfg.redact(rules, "x" + prefix + before), \
                (rule["name"], before)


def test_the_two_trace_damaging_rules_are_fixed():
    """Found by the trace replay (PC, 2026-12-08), as plan §3.0.2 predicted for two of them."""
    rules = gencfg.load_redaction_rules()
    assert gencfg.redact(rules, "risk-based-supervision-framework") == "risk-based-supervision-framework"
    value = '{"content": "headers = {\\"Cookie: session\\"}\\nrest of the prompt"}'
    import json
    assert json.loads(gencfg.redact(rules, value))["content"].endswith("rest of the prompt")
    # The third, which the plan didn't predict: an address "starting" on the n of an escaped newline.
    assert json.loads(gencfg.redact(rules, json.dumps({"v": "notes:\n\n@RTK.md"})))["v"] == "notes:\n\n@RTK.md"


def test_an_extra_rule_that_breaks_json_is_refused():
    # Starting anywhere, a rule can take the letter of an escape (the n of \n) as its first character.
    with pytest.raises(gencfg.RegistryError, match="breaks JSON-encoded trace values"):
        gencfg.merge_redaction(gencfg.load_redaction_rules(), _extra(
            regex=r"[a-z]+-EMP-[0-9]{6}", replacement="<emp>",
            must_change=[["n-EMP-123456", "<emp>"]], must_keep=["nEMP-123456"]))


def test_an_extra_rule_starting_with_a_word_boundary_is_warned_about(tmp_path, monkeypatch, capsys):
    import json
    f = tmp_path / "redaction.extra.json"
    f.write_text(json.dumps(EXTRA), encoding="utf-8")                # EXTRA's rule starts with \b
    monkeypatch.setattr(gencfg, "EXTRA_REDACTION", f)
    gencfg.generate()
    assert "employee_number misses a match right after an escaped newline" in capsys.readouterr().err


# ── feedback: blocks (services/feedback-api) ─────────────────────────────────────────────────────────────


def test_a_feedback_block_is_checked_and_leaves_the_collector_config_alone():
    with_feedback = MULTI.replace("  team-a:\n", "  team-a:\n    feedback:\n      context_keys: [sources]\n")
    assert with_feedback != MULTI and _render(with_feedback) == _render(MULTI)
    with pytest.raises(gencfg.RegistryError, match="type must be one of"):
        gencfg.load_registry(MULTI.replace("  team-a:\n", "  team-a:\n    feedback: {kinds: {a: {type: text}}}\n"))


# ── A deployment's extra redaction rules (redaction.extra.json) ─────────────────────────────────────────────────

EXTRA = {
    "patterns": [{
        "name": "employee_number",
        "regex": r"\bEMP-[0-9]{6}\b",
        "replacement": "EMP-<redacted>",
        "must_change": [["by EMP-123456 today", "by EMP-<redacted> today"]],
        "must_keep": ["EMP-12", "TEMP-123456"],
    }],
    "sensitive_keys": ["employee_id"],
}


def _extra(**changes):
    import copy
    e = copy.deepcopy(EXTRA)
    e["patterns"][0].update(changes)
    return e


def test_extra_rules_run_after_every_platform_rule():
    merged = gencfg.merge_redaction(gencfg.load_redaction_rules(), EXTRA)
    text = gencfg.render(gencfg.load_registry(MULTI), TEMPLATE, redaction=merged)
    names = [r["name"] for r in merged["patterns"]]
    assert names[-1] == "employee_number" and len(names) == len(gencfg.load_redaction_rules()["patterns"]) + 1
    positions = [text.index(f"# {n}\n") for n in names]
    assert positions == sorted(positions)


def test_extra_sensitive_keys_are_dropped_besides_the_platforms():
    import re
    merged = gencfg.merge_redaction(gencfg.load_redaction_rules(), EXTRA)
    keys = re.compile(merged["sensitive_keys"]["regex"])
    assert all(keys.search(k) for k in ["employee_id", "EMPLOYEE_ID", "password", "api_key"])
    assert not any(keys.search(k) for k in ["tokens", "employee_ids", "my_employee_id"])
    text = gencfg.render(gencfg.load_registry(MULTI), TEMPLATE, redaction=merged)
    st = yaml.safe_load(text)["processors"]["transform/log_redaction"]["log_statements"][0]["statements"]
    assert st[-1].startswith("delete_matching_keys(attributes, ") and "employee_id" in st[-1]


@pytest.mark.parametrize("extra, msg", [
    ({**EXTRA, "remove": ["email"]}, "only 'patterns' and 'sensitive_keys'"),
    ({"patterns": [], "sensitive_keys": []}, "one has entries"),
    (_extra(name="email"), "taken"),
    (_extra(regex="(?<=id )[0-9]+"), "lookaround"),
    (_extra(regex=r"(a)\1"), "backreferences"),
    (_extra(regex="(unclosed"), "employee_number"),
    (_extra(must_change=[]), "must_change"),
    (_extra(must_change=[["by EMP-123456", "by EMP-123456"]]), "becomes"),
    (_extra(must_keep=["EMP-654321"]), "must stay"),
    ({"sensitive_keys": ["employee id"]}, "exact name"),
])
def test_a_wrong_extra_rule_is_refused(extra, msg):
    with pytest.raises(gencfg.RegistryError, match=msg):
        gencfg.merge_redaction(gencfg.load_redaction_rules(), extra)


def test_an_extra_rule_is_checked_with_the_platforms_rules_in_place():
    # The platform's email rule runs first, so an extra rule can't expect to see the address.
    with pytest.raises(gencfg.RegistryError, match="becomes"):
        gencfg.merge_redaction(gencfg.load_redaction_rules(), _extra(
            regex=r"[a-z]+@corp\.example", replacement="<staff>",
            must_change=[["from ann@corp.example", "from <staff>"]], must_keep=[]))


def test_generate_takes_the_extra_file_when_there_is_one(tmp_path, monkeypatch):
    import json
    f = tmp_path / "redaction.extra.json"
    f.write_text(json.dumps(EXTRA), encoding="utf-8")
    monkeypatch.setattr(gencfg, "EXTRA_REDACTION", f)
    assert "# employee_number\n" in gencfg.generate()[1]
    monkeypatch.setattr(gencfg, "EXTRA_REDACTION", tmp_path / "none.json")
    assert "# employee_number\n" not in gencfg.generate()[1]


def test_no_replacement_reads_differently_in_the_collector():
    """RE2 reads "$1sk" as the group named "1sk" (empty); Python as group 1, then "sk". The Collector wrote
    'OPENAI_API_KEY-<redacted>' where the tests expected 'OPENAI_API_KEY=sk-<redacted>' (check_collector_redaction,
    2026-12-08). "${1}sk" means the same in both."""
    assert gencfg.ambiguous_replacements(gencfg.load_redaction_rules()) == []
    assert gencfg.ambiguous_replacements({"patterns": [{"name": "a", "replacement": "$1x"},
                                                       {"name": "b", "replacement": "${1}x $1$2 $12 $1<y>"}]}) == ["a"]
    assert gencfg.redact({"patterns": [{"regex": "(a)(b)", "replacement": "${1}x$2"}]}, "ab") == "axb"


def test_an_extra_rule_with_an_ambiguous_replacement_is_refused():
    with pytest.raises(gencfg.RegistryError, match="write \$\{1\} before a letter"):
        gencfg.merge_redaction(gencfg.load_redaction_rules(), _extra(regex=r"(by )EMP-[0-9]{6}",
                                                                     replacement="$1EMP-<redacted>"))
