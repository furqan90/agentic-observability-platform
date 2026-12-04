"""The service's own record (Postgres): the truth. LangFuse's scores are brought in line with it by scores.py.

One row per (project, target, kind, judge). Sending again replaces it. ``version`` rises on every change, so a
score send that was overtaken never marks the newer feedback as sent. ``stale_scores`` are LangFuse score ids to
delete (a reason no longer chosen); ``deleted_ids`` counts each fixed id's deletions, because a deleted id must not
be used again (scores.py). A withdrawn feedback stays a day as a marker, its texts removed, to remember them.
"""

from __future__ import annotations

import json
import re

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

IDENTITY = ("project", "trace_id", "observation_id", "session_id", "kind", "judge_kind", "judge_id")
DDL = """
create table if not exists feedback (
  project text not null, trace_id text not null, observation_id text not null, session_id text not null,
  kind text not null, judge_kind text not null, judge_id text not null,
  value jsonb not null, reasons jsonb not null, comment text, correction text, expected_sources jsonb not null,
  context jsonb not null, environment text,
  version bigint not null default 1, withdrawn boolean not null default false,
  stale_scores jsonb not null default '[]', deleted_ids jsonb not null default '{}', scores_pending boolean not null default true,
  attempts int not null default 0, next_try_at timestamptz not null default now(), scores_sent_at timestamptz,
  created_at timestamptz not null default now(), updated_at timestamptz not null default now(),
  primary key (project, trace_id, observation_id, session_id, kind, judge_kind, judge_id));
create index if not exists feedback_due on feedback (next_try_at) where scores_pending;
create index if not exists feedback_withdrawn on feedback (updated_at) where withdrawn;
create index if not exists feedback_recent on feedback (project, updated_at desc);
"""
WHERE = " and ".join(f"{c} = %({c})s" for c in IDENTITY)


def ensure_database(dsn: str) -> None:
    """Create the database the DSN names when it doesn't exist yet (an existing stack's first start).

    One that exists is only connected to: its user needs no right to create databases, nor the "postgres" database.
    """
    try:
        psycopg.connect(dsn).close()
        return
    except psycopg.OperationalError as e:                             # missing, or something else: libpq gives no code
        refused = e
    info = psycopg.conninfo.conninfo_to_dict(dsn)
    name = info.get("dbname", "")
    with psycopg.connect(psycopg.conninfo.make_conninfo(**{**info, "dbname": "postgres"}), autocommit=True) as c:
        if c.execute("select 1 from pg_database where datname = %s", (name,)).fetchone():
            raise refused
        if not re.match(r"^[a-z][a-z0-9_]*$", name):
            raise ValueError("FEEDBACK_DATABASE_URL must name an existing database, or one to create in lowercase letters, "
                             "digits and _")
        try:
            c.execute(f'create database "{name}"')
        except (psycopg.errors.DuplicateDatabase, psycopg.errors.UniqueViolation):
            pass                                                      # another worker was first
        except psycopg.errors.InsufficientPrivilege:
            raise RuntimeError(f"The database {name!r} doesn't exist and this user may not create it. "
                               "Create it, owned by this user.") from None


def _lock(c, ident: dict) -> None:
    """One change at a time per feedback, including two first votes arriving together."""
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", ("\x1f".join(ident[k] for k in IDENTITY),))


def _dropped(old: dict, still_wanted, score_ids) -> "tuple[str, str]":
    """The old row's scores that aren't wanted any more: (stale_scores, deleted_ids) as JSON."""
    stale, deleted = list(old["stale_scores"]), dict(old["deleted_ids"])
    for base, current in score_ids(old).items():
        if base not in still_wanted:
            stale.append(current)
            deleted[base] = deleted.get(base, 0) + 1
    return json.dumps(stale), json.dumps(deleted)


class Store:
    def __init__(self, dsn: str):
        self.pool = ConnectionPool(dsn, min_size=1, max_size=8, timeout=5, open=True,
                                   kwargs={"row_factory": dict_row, "options": "-c statement_timeout=10000"})
        with self.pool.connection() as c:
            c.execute("select pg_advisory_xact_lock(727001)")         # several workers starting at once
            c.execute(DDL)

    def ping(self) -> None:
        with self.pool.connection() as c:
            c.execute("select 1")

    def put(self, ident: dict, content: dict, score_ids) -> bool:
        """Store or replace; True when it replaced. *score_ids(row)*: {fixed id: id in use} of that row's scores."""
        p = {**ident, **content,
             **{k: json.dumps(content[k]) for k in ("value", "reasons", "expected_sources", "context")}}
        with self.pool.connection() as c:
            _lock(c, ident)
            old = c.execute(f"select * from feedback where {WHERE}", ident).fetchone()
            if old is None:
                cols = (*IDENTITY, "value", "reasons", "comment", "correction", "expected_sources", "context", "environment")
                c.execute(f"insert into feedback ({', '.join(cols)}) values ({', '.join(f'%({x})s' for x in cols)})", p)
                return False
            stale, deleted = _dropped(old, score_ids({**ident, **content}), score_ids)
            c.execute(f"""update feedback set value=%(value)s, reasons=%(reasons)s, comment=%(comment)s,
                correction=%(correction)s, expected_sources=%(expected_sources)s, context=%(context)s,
                environment=%(environment)s, version=version+1, withdrawn=false, stale_scores=%(stale)s, deleted_ids=%(deleted)s,
                scores_pending=true, attempts=0, next_try_at=now(), scores_sent_at=null, updated_at=now()
                where {WHERE}""", {**p, "stale": stale, "deleted": deleted})
            return not old["withdrawn"]

    def withdraw(self, ident: dict, score_ids) -> bool:
        with self.pool.connection() as c:
            _lock(c, ident)
            old = c.execute(f"select * from feedback where {WHERE} and not withdrawn", ident).fetchone()
            if old is None:
                return False
            stale, deleted = _dropped(old, {}, score_ids)
            c.execute(f"""update feedback set withdrawn=true, comment=null, correction=null, version=version+1,
                stale_scores=%(stale)s, deleted_ids=%(deleted)s, scores_pending=true, attempts=0, next_try_at=now(), updated_at=now()
                where {WHERE}""", {**ident, "stale": stale, "deleted": deleted})
            return True

    def list(self, project: str, *, trace_id=None, kind=None, judge_kind=None, since=None, limit=100) -> list:
        q, p = "select * from feedback where project = %(project)s and not withdrawn", {"project": project, "limit": limit}
        for col, v in (("trace_id", trace_id), ("kind", kind), ("judge_kind", judge_kind)):
            if v:
                q += f" and {col} = %({col})s"
                p[col] = v
        if since:
            q += " and updated_at >= %(since)s"
            p["since"] = since
        with self.pool.connection() as c:
            return c.execute(q + " order by updated_at desc, trace_id limit %(limit)s", p).fetchall()

    # ── scores still to send (scores.py) ─────────────────────────────────────

    def claim_due(self, limit: int = 5) -> list:
        """Due rows, leased for two minutes so two workers don't send the same one."""
        with self.pool.connection() as c:
            c.execute("delete from feedback where withdrawn and not scores_pending and updated_at < now() - interval '1 day'")
            return c.execute("""update feedback set next_try_at = now() + interval '120 seconds', attempts = attempts + 1
                where ctid in (select ctid from feedback where scores_pending and next_try_at <= now()
                               order by next_try_at limit %s for update skip locked) returning *""", (limit,)).fetchall()

    def sent(self, row: dict) -> None:
        """LangFuse accepted all of *row*. The deletes are done even if the feedback has changed since: their ids are
        never used again."""
        p = {**{k: row[k] for k in IDENTITY}, "v": row["version"], "deleted": list(row["stale_scores"])}
        with self.pool.connection() as c:
            if p["deleted"]:
                c.execute(f"update feedback set stale_scores = stale_scores - %(deleted)s::text[] where {WHERE}", p)
            c.execute(f"""update feedback set scores_pending=false, stale_scores='[]', scores_sent_at=now()
                where {WHERE} and version = %(v)s""", p)

    def failed(self, row: dict, delay: float) -> None:
        p = {**{k: row[k] for k in IDENTITY}, "v": row["version"], "d": delay}
        with self.pool.connection() as c:
            c.execute(f"""update feedback set next_try_at = now() + make_interval(secs => %(d)s)
                where {WHERE} and version = %(v)s""", p)
