"""Check an implementation's files against ci/settings.schema. Standard library only.

    python scripts/check-settings.py --settings settings.env --env .env [--projects langfuse-projects.env]
                                     [--override compose.override.yml] [--schema ci/settings.schema]

Prints the settings with their defaults filled in (NAME=value, one per line) and exits 0; or prints why not to
stderr and exits 1. Secrets are never printed: ci/deploy.sh hands it the env files with their secret values masked.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FILES = {"settings", "env", "projects", "built"}
KINDS = {"path", "count", "name", "host", "bind", "url", "text", "secret", "layout"}


class Entry:
    def __init__(self, name: str, file: str, need: str, default: str, kind: str, what: str):
        self.prefix = name.endswith("*")
        self.name = name.rstrip("*")
        self.file, self.need, self.kind, self.what = file, need, kind, what
        self.default = None if default == "-" else default

    def matches(self, name: str) -> bool:
        return name.startswith(self.name) if self.prefix else name == self.name


def load_schema(path: Path) -> list[Entry]:
    entries = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 5)
        if len(parts) < 5:
            raise ValueError(f"{path.name}:{n}: expected name, file, need, default, kind, what")
        e = Entry(*parts[:5], parts[5] if len(parts) > 5 else "")
        if e.file not in FILES or e.need not in {"required", "optional"} or e.kind not in KINDS:
            raise ValueError(f"{path.name}:{n}: unknown file, need or kind")
        if e.need == "required" and e.default is not None:
            raise ValueError(f"{path.name}:{n}: a required setting has no default")
        entries.append(e)
    return entries


def read_env(path: Path | None, strict: bool) -> dict[str, str]:
    """NAME=value lines, as Compose reads them: the last one wins, surrounding quotes dropped."""
    if path is None:
        return {}
    values, bad = {}, []
    for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, eq, value = line.partition("=")
        if not eq or not NAME.fullmatch(name):
            bad.append(f"{path.name}:{n}: not NAME=value")
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    if bad and strict:
        raise ValueError("; ".join(bad))
    return values


def kind_error(kind: str, value: str) -> str | None:
    if kind == "path":
        if " " in value or not re.fullmatch(r"/[^/]+/[^/].*", value):
            return "a full path on the Docker host, at least two folders deep, no spaces"
    elif kind == "count":
        if not re.fullmatch(r"[1-9][0-9]*", value):
            return "a whole number from 1"
    elif kind == "name":
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
            return "lower case letters, digits, '-' and '_'"
    elif kind == "host":
        if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?", value):
            return "a host name or address"
    elif kind == "bind":
        if not re.fullmatch(r"(([0-9.]+|\[[0-9a-fA-F:]+\]):)?[0-9]{1,5}", value) or not 0 < int(value.rsplit(":", 1)[-1]) < 65536:
            return "a port, or an address and a port (127.0.0.1:8030)"
    elif kind == "layout":
        if value not in {"local", "vm"}:
            return "local or vm"
    elif kind == "url":
        if not re.fullmatch(r"https?://[^\s/]+(/\S*)?", value):
            return "an http:// or https:// address"
    return None


def check(schema: list[Entry], settings: dict[str, str], env: dict[str, str], projects: dict[str, str],
          override_names: set[str]) -> tuple[list[str], list[str], dict[str, str]]:
    errors, notes = [], []

    def entry(name: str) -> Entry | None:
        return next((e for e in schema if e.matches(name)), None)

    for name in settings:
        e = entry(name)
        if e is None:
            if name not in override_names:
                errors.append(f"settings.env: {name} isn't a setting (ci/settings.schema), and compose.override.yml doesn't use it")
        elif e.file == "built":
            errors.append(f"settings.env: {name} is built by the compose file: set its parts instead ({e.what})")
        elif e.file != "settings":
            errors.append(f"settings.env: {name} belongs in the {'.env' if e.file == 'env' else 'projects env file'}, "
                          "not in settings.env, which is kept in git")
    for name in env:
        e = entry(name)
        if e is None:
            notes.append(name)
        elif e.file == "settings":
            default = f", or leave it out for the default ({e.default})" if e.default else ""
            errors.append(f".env: {name} is a setting: put it in settings.env{default}")
        elif e.file == "built":
            errors.append(f".env: {name} is now {e.what}; remove it from the .env")
        elif e.file == "projects":
            errors.append(f".env: {name} belongs in the projects env file: the services read it only from there")
    for name in projects:
        e = entry(name)
        if e is None or e.file != "projects":
            errors.append(f"projects env file: {name} isn't a project's credential (LANGFUSE_OTEL_AUTH_*, FEEDBACK_KEY_*)")

    resolved = {}
    for e in schema:
        if e.prefix or e.file == "built":
            continue
        where = settings if e.file == "settings" else env
        value = where.get(e.name, "")
        if not value:
            if e.need == "required":
                errors.append(f"{'settings.env' if e.file == 'settings' else '.env'}: {e.name} is missing ({e.what})")
                continue
            value = e.default or ""
        if value and e.kind != "secret":
            why = kind_error(e.kind, value)
            if why:
                errors.append(f"{e.name}: {why}")
                continue
        if e.file == "settings":
            resolved[e.name] = value
    for name in settings:
        if name not in resolved and name in override_names:
            resolved[name] = settings[name]

    obs, backup = resolved.get("OBS_DIR"), resolved.get("BACKUP_DIR")
    if obs and backup and (backup.rstrip("/") + "/").startswith(obs.rstrip("/") + "/"):
        errors.append("BACKUP_DIR can't be inside OBS_DIR")
    # Their defaults are this machine's addresses, which a VM's users can't open.
    if resolved.get("OBS_LAYOUT") == "vm":
        for name in ("LANGFUSE_PUBLIC_URL", "GRAFANA_PUBLIC_URL"):
            if not settings.get(name):
                errors.append(f"settings.env: {name} is needed with OBS_LAYOUT=vm (the address people open)")
    return errors, sorted(set(notes)), resolved


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--schema", type=Path, default=ROOT / "ci" / "settings.schema")
    ap.add_argument("--settings", type=Path, required=True)
    ap.add_argument("--env", type=Path, required=True)
    ap.add_argument("--projects", type=Path)
    ap.add_argument("--override", type=Path)
    args = ap.parse_args(argv)
    try:
        schema = load_schema(args.schema)
        settings = read_env(args.settings, strict=True)
        env, projects = read_env(args.env, strict=False), read_env(args.projects, strict=False)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    used = set()
    if args.override and args.override.exists():
        used = set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)", args.override.read_text(encoding="utf-8")))
    errors, notes, resolved = check(schema, settings, env, projects, used)
    if notes:
        print("passed to LangFuse as they are (not in ci/settings.schema): " + " ".join(notes), file=sys.stderr)
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1
    for k, v in resolved.items():
        print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
