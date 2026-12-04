"""Tests for ci/release-image.sh's checks (DRY_RUN: no Docker) and the compose file's feedback-api image.

Run from repo root:  pytest scripts/tests
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose" / "docker-compose.yml").read_text(encoding="utf-8")
SERVICE = COMPOSE[COMPOSE.index("\n  feedback-api:"):COMPOSE.index("\n  prometheus:")]

# Git for Windows' bash on Windows, not WSL's (System32), which can't read these paths.
BASH = shutil.which("bash")
if BASH and "system32" in BASH.lower():
    BASH = None
needs_bash = pytest.mark.skipif(not BASH or not shutil.which("git"), reason="needs bash and git")


def test_compose_pulls_a_released_feedback_api_and_never_builds_it():
    assert "build:" not in SERVICE
    assert re.search(r"^    image: ghcr\.io/[a-z0-9-]+/feedback-api:[0-9]+\.[0-9]+\.[0-9]+$", SERVICE, flags=re.M)


def test_the_deploy_scripts_build_nothing_by_name():
    for script in ("deploy.sh", "vm-deploy.sh"):
        assert "build -q feedback-api" not in (ROOT / "ci" / script).read_text(encoding="utf-8"), script


def _repo(tmp_path, compose_text, tag):
    repo = tmp_path / "platform"
    (repo / "docker-compose").mkdir(parents=True)
    (repo / "docker-compose" / "docker-compose.yml").write_text(compose_text, encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "release"], check=True)
    subprocess.run(git + ["tag", tag], check=True)
    return repo


def _release(repo, tag):
    script = (ROOT / "ci" / "release-image.sh").as_posix()
    env_line = f"PLATFORM_REPO='{repo.as_posix()}' DRY_RUN=1"
    return subprocess.run([BASH, "-c", f"{env_line} bash '{script}' '{tag}'"], capture_output=True, text=True)


def _version():
    return re.search(r"feedback-api:([0-9.]+)$", SERVICE, flags=re.M).group(1)


@needs_bash
@pytest.mark.parametrize("suffix", ["", "-rc.1"])
def test_a_tag_naming_its_own_image_passes(tmp_path, suffix):
    tag = f"v{_version()}{suffix}"
    out = _release(_repo(tmp_path, COMPOSE, tag), tag)
    assert out.returncode == 0, out.stderr
    assert re.search(rf"-> ghcr\.io/\S+/feedback-api:{re.escape(tag[1:])}$", out.stdout, flags=re.M)
    assert "dry run" in out.stdout


@needs_bash
def test_a_tag_whose_compose_names_another_version_is_refused(tmp_path):
    out = _release(_repo(tmp_path, COMPOSE, "v9.9.9"), "v9.9.9")
    assert out.returncode == 1 and "Raise it in the release commit" in out.stderr


@needs_bash
@pytest.mark.parametrize("tag", ["", "1.0.0", "v1.0", "v1.0.0_rc", "dev"])
def test_a_tag_that_isnt_a_version_is_refused(tmp_path, tag):
    out = _release(tmp_path, tag)
    assert out.returncode == 1 and "must look like v1.2.0" in out.stderr
