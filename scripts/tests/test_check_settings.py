"""Tests for scripts/check-settings.py and ci/settings.schema.

Run from repo root:  pytest scripts/tests
"""

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("checkset", ROOT / "scripts" / "check-settings.py")
checkset = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checkset)

SCHEMA = checkset.load_schema(ROOT / "ci" / "settings.schema")
COMPOSE = (ROOT / "docker-compose" / "docker-compose.yml").read_text(encoding="utf-8")
COMPOSE_VM = (ROOT / "docker-compose" / "docker-compose.vm.yml").read_text(encoding="utf-8")

SETTINGS = """# a folder's settings
OBS_DIR=/srv/obs/stack
OBS_PROJECT=obs
BACKUP_DIR=/srv/obs-backups
FEEDBACK_BIND=127.0.0.1:8030
"""
# Masked, as ci/deploy.sh hands it over: the schema's non-secret values, "x" for the others.
ENV = "\n".join(f"{e.name}=x" for e in SCHEMA if e.file == "env" and e.kind == "secret") + """
NEXTAUTH_URL=http://localhost:3000
LANGFUSE_S3_EVENT_UPLOAD_BUCKET=langfuse
LANGFUSE_S3_EVENT_UPLOAD_REGION=auto
LANGFUSE_OTEL_AUTH=x
"""


def run(tmp_path, settings=SETTINGS, env=ENV, projects=None, override=None):
    files = {"settings.env": settings, "env": env, "projects": projects, "override.yml": override}
    args = ["--schema", str(ROOT / "ci" / "settings.schema")]
    for name, text in files.items():
        if text is None:
            continue
        (tmp_path / name).write_text(text, encoding="utf-8")
        flag = {"settings.env": "--settings", "env": "--env", "projects": "--projects", "override.yml": "--override"}[name]
        args += [flag, str(tmp_path / name)]
    return args


def test_a_complete_folder_passes_with_defaults_filled_in(tmp_path, capsys):
    assert checkset.main(run(tmp_path)) == 0
    out = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert out["OBS_DIR"] == "/srv/obs/stack" and out["BACKUP_KEEP"] == "5" and out["DEPLOY_ENV"] == "local"
    assert out["OBS_PROFILE"] == ""


@pytest.mark.parametrize("line, why", [
    ("OBS_DIRR=/srv/x/y", "OBS_DIRR isn't a setting"),
    ("POSTGRES_PASSWORD=hunter2", "POSTGRES_PASSWORD belongs in the .env"),
    ("FEEDBACK_KEY_AGENTS=k", "FEEDBACK_KEY_AGENTS belongs in the projects env file"),
    ("BACKUP_KEEP=0", "BACKUP_KEEP: a whole number from 1"),
    ("OBS_DIR=/obs", "OBS_DIR: a full path"),
    ("OBS_DIR=/srv/my obs", "OBS_DIR: a full path"),
    ("OBS_PROJECT=My-Stack", "OBS_PROJECT: lower case"),
    ("FEEDBACK_BIND=0.0.0.0:99999", "FEEDBACK_BIND: a port"),
    ("LANGFUSE_PUBLIC_URL=langfuse.example.com", "LANGFUSE_PUBLIC_URL: an http://"),
    ("BACKUP_DIR=/srv/obs/stack/backups", "BACKUP_DIR can't be inside OBS_DIR"),
    ("just words", "not NAME=value"),
    ("POSTGRES_HOST=db.example.com:5432", "POSTGRES_HOST: a host name"),
    ("DATABASE_URL=postgresql://u:p@db/x", "DATABASE_URL is built by the compose file"),
])
def test_a_wrong_setting_is_refused(tmp_path, capsys, line, why):
    assert checkset.main(run(tmp_path, settings=SETTINGS + line + "\n")) == 1
    assert why in capsys.readouterr().err


def test_a_value_is_never_printed_in_a_refusal(tmp_path, capsys):
    checkset.main(run(tmp_path, settings=SETTINGS + "POSTGRES_PASSWORD=hunter2\n"))
    out = capsys.readouterr()
    assert "hunter2" not in out.err + out.out


@pytest.mark.parametrize("name", ["OBS_DIR", "OBS_PROJECT", "BACKUP_DIR"])
def test_a_missing_required_setting_is_refused(tmp_path, capsys, name):
    settings = "".join(l + "\n" for l in SETTINGS.splitlines() if not l.startswith(name + "="))
    assert checkset.main(run(tmp_path, settings=settings)) == 1
    assert f"settings.env: {name} is missing" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["NEXTAUTH_SECRET", "GRAFANA_ADMIN_PASSWORD", "NEXTAUTH_URL"])
def test_a_missing_or_empty_env_name_is_refused(tmp_path, capsys, name):
    env = re.sub(rf"^{name}=.*$", f"{name}=", ENV, flags=re.M)
    assert checkset.main(run(tmp_path, env=env)) == 1
    assert f".env: {name} is missing" in capsys.readouterr().err


def test_a_setting_in_the_env_is_refused(tmp_path, capsys):
    assert checkset.main(run(tmp_path, env=ENV + "OBS_DIR=/srv/a/b\n")) == 1
    assert ".env: OBS_DIR is a setting" in capsys.readouterr().err


def test_other_env_names_go_to_langfuse_and_are_only_listed(tmp_path, capsys):
    assert checkset.main(run(tmp_path, env=ENV + "LANGFUSE_LOG_LEVEL=x\n")) == 0
    assert "LANGFUSE_LOG_LEVEL" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["FEEDBACK_KEY_AGENTS", "LANGFUSE_OTEL_AUTH_OTHER"])
def test_a_project_credential_in_the_env_is_refused(tmp_path, capsys, name):
    assert checkset.main(run(tmp_path, env=ENV + f"{name}=x\n")) == 1
    assert f".env: {name} belongs in the projects env file" in capsys.readouterr().err


def test_the_projects_file_holds_only_project_credentials(tmp_path, capsys):
    good = "LANGFUSE_OTEL_AUTH_OTHER=x\nFEEDBACK_KEY_AGENTS=x\n"
    assert checkset.main(run(tmp_path, projects=good)) == 0
    assert checkset.main(run(tmp_path, projects=good + "GRAFANA_ADMIN_PASSWORD=x\n")) == 1
    assert "GRAFANA_ADMIN_PASSWORD isn't a project's credential" in capsys.readouterr().err


def test_a_name_the_folders_override_uses_is_allowed(tmp_path, capsys):
    override = "services:\n  grafana:\n    ports: ['${GRAFANA_HOST_PORT:-3001}:3000']\n"
    assert checkset.main(run(tmp_path, settings=SETTINGS + "GRAFANA_HOST_PORT=3101\n", override=override)) == 0
    assert "GRAFANA_HOST_PORT=3101" in capsys.readouterr().out
    assert checkset.main(run(tmp_path, settings=SETTINGS + "GRAFANA_HOST_PORT=3101\n")) == 1


def test_quotes_and_windows_line_endings_are_read_as_compose_does(tmp_path, capsys):
    settings = SETTINGS.replace("OBS_PROJECT=obs", 'OBS_PROJECT="obs"').replace("\n", "\r\n")
    assert checkset.main(run(tmp_path, settings=settings)) == 0
    assert "OBS_PROJECT=obs\n" in capsys.readouterr().out


# ── The schema against the compose file ────────────────────────────────────────────────────────────────────────────

def _compose_vars(text=COMPOSE):
    return {m[0]: (m[2] if m[1] else None) for m in re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}", text)}


@pytest.mark.parametrize("text", [COMPOSE, COMPOSE_VM], ids=["base", "vm"])
def test_every_name_the_compose_file_reads_is_in_the_schema(text):
    known = lambda n: any(e.matches(n) for e in SCHEMA)
    names = set(_compose_vars(text)) | set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*):\?", text))
    assert [n for n in names if not known(n)] == []


@pytest.mark.parametrize("text", [COMPOSE, COMPOSE_VM], ids=["base", "vm"])
def test_the_schemas_defaults_are_the_compose_files(text):
    for name, default in _compose_vars(text).items():
        e = next(e for e in SCHEMA if e.matches(name))
        if e.file == "settings":
            assert e.default == default, name


def test_every_name_in_env_example_is_in_the_schema_and_in_the_env_file():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in re.findall(r"^([A-Z_][A-Z0-9_]*)=", example, flags=re.M):
        e = next((e for e in SCHEMA if e.matches(name)), None)
        assert e is not None and e.file in {"env", "projects"}, name


# ── deploy.sh's masking: no secret reaches the check's container ───────────────────────────────────────────────────

AWKS = [a for a in ("gawk", "mawk", "busybox") if shutil.which(a)]


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash") or not AWKS, reason="needs Linux's bash and an awk")
@pytest.mark.parametrize("awk", AWKS)
def test_deploy_masks_every_secret_and_keeps_the_settings(tmp_path, awk):
    deploy = (ROOT / "ci" / "deploy.sh").read_text(encoding="utf-8").replace("\r\n", "\n")
    fn = re.search(r"^masked\(\) \{.*?^\}\n", deploy, flags=re.M | re.S).group(0)
    (tmp_path / "env").write_text('POSTGRES_PASSWORD="hunter2"\r\nREDIS_HOST=redis\r\nEMPTY=\nQUOTED_EMPTY=""\n'
                                  "LANGFUSE_LOG_LEVEL=debug\nLANGFUSE_OTEL_AUTH_X=c2VjcmV0\n", encoding="utf-8")
    awk_cmd = "busybox awk" if awk == "busybox" else awk
    script = f"awk() {{ {awk_cmd} \"$@\"; }}\n{fn}cd '{ROOT.as_posix()}' && masked '{(tmp_path / 'env').as_posix()}'"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == ["POSTGRES_PASSWORD=x", "REDIS_HOST=redis", "EMPTY=", "QUOTED_EMPTY=",
                                "LANGFUSE_LOG_LEVEL=x", "LANGFUSE_OTEL_AUTH_X=x"]


def test_loki_reads_its_retention_from_the_setting():
    loki = (ROOT / "loki" / "loki-config.yaml").read_text(encoding="utf-8")
    assert re.search(r"^\s*retention_period: \$\{LOKI_RETENTION_DAYS:-30\}d", loki, flags=re.M)
    block = COMPOSE[COMPOSE.index("\n  loki:"):COMPOSE.index("\n  grafana:")]
    assert "-config.expand-env=true" in block and "LOKI_RETENTION_DAYS: ${LOKI_RETENTION_DAYS:-30}" in block
    assert "--storage.tsdb.retention.time=${PROMETHEUS_RETENTION_DAYS:-30}d" in COMPOSE


@pytest.mark.parametrize("name", ["DATABASE_URL", "CLICKHOUSE_URL", "CLICKHOUSE_MIGRATION_URL", "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT"])
def test_an_address_the_compose_file_builds_is_refused_in_the_env(tmp_path, capsys, name):
    assert checkset.main(run(tmp_path, env=ENV + f"{name}=x\n")) == 1
    assert f".env: {name} is now built from" in capsys.readouterr().err


def test_outside_data_services_are_settings(tmp_path, capsys):
    outside = ("POSTGRES_HOST=pg.internal.example\nPOSTGRES_PORT=6432\nCLICKHOUSE_HOST=10.1.2.3\n"
               "REDIS_HOST=redis.example\nS3_ENDPOINT=https://s3.eu-west-1.amazonaws.com\n")
    assert checkset.main(run(tmp_path, settings=SETTINGS + outside)) == 0
    out = capsys.readouterr().out
    assert "POSTGRES_PORT=6432" in out and "CLICKHOUSE_HTTP_PORT=8123" in out and "REDIS_PORT=6379" in out


VM = "OBS_LAYOUT=vm\nLANGFUSE_PUBLIC_URL=http://vm.example:3000\nGRAFANA_PUBLIC_URL=http://vm.example:3001\n"


def test_the_vm_layout_passes_with_its_addresses(tmp_path, capsys):
    assert checkset.main(run(tmp_path, settings=SETTINGS + VM + "OBS_PROFILE=linux\n")) == 0
    out = capsys.readouterr().out
    assert "OBS_LAYOUT=vm" in out and "TELEMETRY_NETWORK=telemetry" in out and "LANGFUSE_PORT=3000" in out


@pytest.mark.parametrize("name", ["LANGFUSE_PUBLIC_URL", "GRAFANA_PUBLIC_URL"])
def test_the_vm_layout_needs_both_public_addresses(tmp_path, capsys, name):
    settings = SETTINGS + "".join(l + "\n" for l in VM.splitlines() if not l.startswith(name))
    assert checkset.main(run(tmp_path, settings=settings)) == 1
    assert f"{name} is needed with OBS_LAYOUT=vm" in capsys.readouterr().err


def test_an_unknown_layout_is_refused(tmp_path, capsys):
    assert checkset.main(run(tmp_path, settings=SETTINGS + "OBS_LAYOUT=cloud\n")) == 1
    assert "OBS_LAYOUT: local or vm" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["LANGFUSE_PUBLIC_URL", "GRAFANA_PUBLIC_URL", "LANGFUSE_PORT", "GRAFANA_PORT", "TELEMETRY_NETWORK"])
def test_an_old_vm_env_line_is_refused_as_a_setting(tmp_path, capsys, name):
    assert checkset.main(run(tmp_path, env=ENV + f"{name}=3000\n")) == 1
    assert f".env: {name} is a setting: put it in settings.env" in capsys.readouterr().err
