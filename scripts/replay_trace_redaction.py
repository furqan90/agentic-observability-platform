#!/usr/bin/env python3
"""Replay real trace content through the redaction rules, offline, before the Collector applies them to traces.

The rules were written for log lines. Traces hold code, prompts and JSON, where a rule can match what it shouldn't
or break a JSON value. This runs a stack's stored trace content through the rules as the Collector would (each
rule in order, on every string) and reports, per project and rule: how many values it changed, samples, and how
many JSON values stopped parsing (must be 0). Nothing is written anywhere but the report.

1. Export the last 30 days from the stack's ClickHouse (read-only; the file holds real trace content, so keep it
   out of every repository and delete it after):

    docker exec observability-clickhouse-1 sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" \\
      --password "$CLICKHOUSE_PASSWORD" -q "SELECT project_id, id, type, name, input, output, status_message,
      metadata FROM observations FINAL WHERE is_deleted = 0 AND start_time > now() - INTERVAL 30 DAY
      FORMAT JSONEachRow"' > observations.jsonl

2. Replay it with the platform's rules plus the deployment's extras:

    python scripts/replay_trace_redaction.py observations.jsonl \\
      --extra <deployments>/<folder>/redaction.extra.json --name cmvz1q2l4...=agentic-coding-platform \\
      --report replay.md

Matches are masked in the report (their first characters and length) unless --reveal is given: the report is
read to find false positives, and a true positive is a secret. Exit 1 if any JSON value would be broken.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("gencfg", ROOT / "scripts" / "gen-collector-config.py")
gencfg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gencfg)

FIELDS = ("input", "output", "status_message")
CONTEXT = 50


def values(row: dict):
    """Every string the Collector would see on this span: input, output, status message, metadata values."""
    for field in FIELDS:
        text = row.get(field)
        if isinstance(text, str) and text:
            yield field, text
    for key, text in (row.get("metadata") or {}).items():
        if isinstance(text, str) and text:
            yield f"metadata.{key}", text


def _parses(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except ValueError:
        return False


def _mask(match: str, reveal: bool) -> str:
    if reveal:
        return match
    return f"{match[:4]}…({len(match)})"


def replay_text(rules: dict, text: str):
    """*text* through every rule in order. Returns the result and, per rule that matched, its matches
    (as found in the text that rule saw)."""
    hits: dict[str, list[tuple[int, str, str]]] = {}
    for rule in rules["patterns"]:
        pattern = re.compile(rule["regex"])
        found = [(m.start(), m.group(0), text) for m in pattern.finditer(text)]
        if found:
            hits[rule["name"]] = found
            text = pattern.sub(gencfg._python_replacement(rule["replacement"]), text)
    return text, hits


class Report:
    def __init__(self, samples: int, reveal: bool) -> None:
        self.samples, self.reveal = samples, reveal
        self.values = defaultdict(int)                   # project -> values seen
        self.changed = defaultdict(int)                  # (project, rule) -> values changed
        self.matches = defaultdict(int)                  # (project, rule) -> matches
        self.json_seen = defaultdict(int)                # project -> JSON values seen
        self.json_broken: list[tuple[str, str, str, str]] = []   # project, observation id, field, rules
        self.shown: dict[tuple[str, str], list[str]] = defaultdict(list)

    def add(self, project: str, obs_id: str, field: str, before: str, after: str, hits: dict) -> None:
        self.values[project] += 1
        for name, found in hits.items():
            self.changed[(project, name)] += 1
            self.matches[(project, name)] += len(found)
            shown = self.shown[(project, name)]
            for start, match, seen in found:
                if len(shown) >= self.samples:
                    break
                left = seen[max(0, start - CONTEXT):start].replace("\n", "\\n")
                right = seen[start + len(match):start + len(match) + CONTEXT].replace("\n", "\\n")
                shown.append(f"`{field}` …{left}⟦{_mask(match, self.reveal)}⟧{right}…")
        if before.lstrip()[:1] in ("{", "[", '"') and _parses(before):
            self.json_seen[project] += 1
            if not _parses(after):
                self.json_broken.append((project, obs_id, field, ", ".join(hits)))

    def markdown(self, rules: dict, names: dict) -> str:
        def label(p):
            return names.get(p, p)
        projects = sorted(self.values)
        out = ["# Trace redaction replay", "",
               f"Rules: {len(rules['patterns'])} ({', '.join(r['name'] for r in rules['patterns'])}).", "",
               "| Project | Values | JSON values | JSON broken |", "|---|---|---|---|"]
        for p in projects:
            broken = sum(1 for b in self.json_broken if b[0] == p)
            out.append(f"| {label(p)} | {self.values[p]} | {self.json_seen[p]} | **{broken}** |")
        out += ["", "## Hits per rule", "", "| Project | Rule | Values changed | Matches |", "|---|---|---|---|"]
        for (p, name), n in sorted(self.changed.items(), key=lambda kv: (label(kv[0][0]), kv[0][1])):
            out.append(f"| {label(p)} | {name} | {n} | {self.matches[(p, name)]} |")
        if self.json_broken:
            out += ["", "## JSON values the rules would break", "", "| Project | Observation | Field | Rules |",
                    "|---|---|---|---|"]
            out += [f"| {label(p)} | {o} | {f} | {r} |" for p, o, f, r in self.json_broken[:200]]
        out += ["", "## Samples", "",
                "Each match is shown as ⟦first characters…(length)⟧ unless --reveal; the context is the text the "
                "rule saw (earlier rules already applied)."]
        for (p, name), shown in sorted(self.shown.items(), key=lambda kv: (label(kv[0][0]), kv[0][1])):
            out += ["", f"### {label(p)} · {name}", ""] + [f"- {s}" for s in shown]
        return "\n".join(out) + "\n"


def load_rules(rules_path: "Path | None", extra_path: "Path | None") -> dict:
    rules = json.loads(rules_path.read_text(encoding="utf-8")) if rules_path else gencfg.load_redaction_rules()
    if extra_path:
        rules = gencfg.merge_redaction(rules, json.loads(extra_path.read_text(encoding="utf-8")))
    return rules


def replay(lines, rules: dict, report: Report) -> None:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        project, obs_id = row.get("project_id", "?"), row.get("id", "?")
        for field, text in values(row):
            after, hits = replay_text(rules, text)
            report.add(project, obs_id, field, text, after, hits)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("export", type=Path, nargs="+", help="JSONEachRow export(s) of the observations table")
    ap.add_argument("--extra", type=Path, help="a deployment's redaction.extra.json")
    ap.add_argument("--rules", type=Path, help="a rule file to try instead of the platform's")
    ap.add_argument("--name", action="append", default=[], metavar="ID=NAME", help="a project id's name")
    ap.add_argument("--samples", type=int, default=10, help="samples per project and rule (default 10)")
    ap.add_argument("--reveal", action="store_true", help="show matches in full (the report then holds secrets)")
    ap.add_argument("--report", type=Path, help="write the report here (default: stdout)")
    args = ap.parse_args(argv)

    rules = load_rules(args.rules, args.extra)
    report = Report(args.samples, args.reveal)
    for path in args.export:
        with path.open(encoding="utf-8") as fh:
            replay(fh, rules, report)
    text = report.markdown(rules, dict(n.split("=", 1) for n in args.name))
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    broken = len(report.json_broken)
    print(f"{sum(report.values.values())} values, {sum(report.changed.values())} changed, "
          f"{broken} JSON values broken", file=sys.stderr)
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
