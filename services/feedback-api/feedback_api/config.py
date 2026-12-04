"""Projects and their keys, from the platform's registry (otel/projects.yaml) and the environment.

For a project <slug> with a ``feedback:`` block (the slug upper-cased, '-' as '_'):
  FEEDBACK_KEY_<SLUG>   its bearer key(s), comma-separated (two while one is being rotated), 32+ characters each
  <auth_env>            base64("public:secret") of its LangFuse project: the one the Collector already uses
Without a key the project takes no feedback.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass

import yaml

from . import schema

MIN_KEY = 32


@dataclass(frozen=True)
class Project:
    slug: str
    schema: dict
    keys: tuple
    langfuse_url: str
    langfuse_auth: str


def env_name(prefix: str, slug: str) -> str:
    return prefix + slug.upper().replace("-", "_")


def load_projects(text: str, env=os.environ) -> "dict[str, Project]":
    data = yaml.safe_load(text) or {}
    out, seen = {}, {}
    for slug, cfg in (data.get("projects") or {}).items():
        cfg = cfg or {}
        if "feedback" not in cfg:
            continue
        key_env = env_name("FEEDBACK_KEY_", slug)
        keys = tuple(k.strip() for k in env.get(key_env, "").split(",") if k.strip())
        for k in keys:
            if len(k) < MIN_KEY:
                raise schema.SchemaError(f"{key_env}: keys need {MIN_KEY}+ characters")
            if k in seen:
                raise schema.SchemaError(f"projects {seen[k]!r} and {slug!r} share a feedback key")
            seen[k] = slug
        endpoint = cfg.get("endpoint") or data.get("langfuse_endpoint") or ""
        out[slug] = Project(slug, schema.load(slug, cfg["feedback"]), keys, endpoint.split("/api/public")[0].rstrip("/"),
                            env.get(cfg.get("auth_env") or env_name("LANGFUSE_OTEL_AUTH_", slug), ""))
    return out


def project_for_key(projects: "dict[str, Project]", authorization: str) -> "Project | None":
    """The project whose key this bearer header holds. Every key is compared, each in constant time."""
    scheme, _, token = (authorization or "").partition(" ")
    found = None
    if scheme.lower() == "bearer":
        for p in projects.values():
            for k in p.keys:
                if hmac.compare_digest(k.encode(), token.strip().encode()):
                    found = p
    return found
