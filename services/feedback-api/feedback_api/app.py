"""Register a judgement against a trace, from any application on the platform.

    POST   /v1/feedback   store or replace            201 new, 200 replaced
    DELETE /v1/feedback   withdraw (body: target, kind, judge)
    GET    /v1/feedback   this project's feedback     ?trace_id= &kind= &judge_kind= &since= &limit=
    GET    /v1/schema     this project's kinds, reasons and limits, for a UI
    GET    /live          the process answers (no database: restart it only when this fails)
    GET    /health        the database answers too (ready for requests)

Auth: `Authorization: Bearer <project feedback key>`. The key decides the project; nothing in a body can name
another one. The key belongs on your server, never in a browser.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

import psycopg
from agentic_observability_sdk import setup
from agentic_observability_sdk.propagation import trace_context
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from starlette.concurrency import run_in_threadpool

from . import schema, scores
from .config import load_projects, project_for_key
from .store import Store, ensure_database

log = logging.getLogger("feedback_api")
MAX_BODY = 64 * 1024
DB_DOWN = (psycopg.OperationalError, psycopg.InterfaceError, PoolTimeout)


@asynccontextmanager
async def lifespan(app: FastAPI):
    with open(os.environ.get("FEEDBACK_REGISTRY", "/etc/feedback/projects.yaml"), encoding="utf-8") as f:
        projects = load_projects(f.read())
    dsn = os.environ["FEEDBACK_DATABASE_URL"]
    await run_in_threadpool(ensure_database, dsn)
    app.state.projects, app.state.store = projects, await run_in_threadpool(Store, dsn)
    app.state.sender = scores.Sender(app.state.store, projects).start()
    log.info("feedback.ready", extra={"projects": ",".join(s for s, p in projects.items() if p.keys)})
    for slug, p in projects.items():
        if p.keys and not p.langfuse_auth:
            log.warning("feedback.no_langfuse_credentials", extra={"project": slug})
    yield
    await run_in_threadpool(app.state.sender.stop)
    await run_in_threadpool(app.state.store.pool.close)


app = FastAPI(title="feedback-api", version="1", description=__doc__, lifespan=lifespan)
setup(os.environ.get("OTEL_SERVICE_NAME") or "feedback-api", app=app, trust_incoming_traceparent=True)


def caller(request: Request, authorization: Annotated[str, Header()] = ""):
    project = project_for_key(request.app.state.projects, authorization)
    if project is None:
        raise HTTPException(401, "A project feedback key is needed (Authorization: Bearer …).",
                            headers={"WWW-Authenticate": "Bearer"})
    return project


async def body_of(request: Request) -> dict:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise HTTPException(413, f"The body is over {MAX_BODY} bytes.")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise HTTPException(422, "The body must be a JSON object.")
    return body


@app.exception_handler(schema.Invalid)
async def _invalid(_request, exc):
    return JSONResponse({"detail": str(exc)}, 422)


async def _db(fn, *args, **kwargs):
    try:
        return await run_in_threadpool(fn, *args, **kwargs)
    except DB_DOWN as e:
        log.error("feedback.store_unavailable", extra={"error_type": type(e).__name__})
        raise HTTPException(503, "Feedback can't be stored right now. Try again.") from None


@app.post("/v1/feedback", status_code=201)
async def register(request: Request, project=Depends(caller)):
    ident, content = schema.check(project.schema, await body_of(request))
    ident["project"] = project.slug
    replaced = await _db(request.app.state.store.put, ident, content, scores.score_ids(project))
    with trace_context(scores.traceparent(ident)):       # the line joins the judged trace; never the texts
        log.info("feedback.received", extra={
            "project": project.slug, "kind": ident["kind"], "value": content["value"],
            "reasons": ",".join(content["reasons"]), "judge": ident["judge_kind"],
            "comment_chars": len(content["comment"] or ""), "correction_chars": len(content["correction"] or ""),
            "replaced": replaced, **{"ctx_" + k: v for k, v in content["context"].items()}})
    request.app.state.sender.wake()
    return JSONResponse({"stored": True, "replaced": replaced}, 200 if replaced else 201)


@app.delete("/v1/feedback")
async def withdraw(request: Request, project=Depends(caller)):
    ident = {**schema.check_identity(project.schema, await body_of(request)), "project": project.slug}
    if not await _db(request.app.state.store.withdraw, ident, scores.score_ids(project)):
        raise HTTPException(404, "No such feedback.")
    with trace_context(scores.traceparent(ident)):
        log.info("feedback.withdrawn", extra={"project": project.slug, "kind": ident["kind"], "judge": ident["judge_kind"]})
    request.app.state.sender.wake()
    return {"withdrawn": True}


@app.get("/v1/feedback")
async def listing(request: Request, project=Depends(caller), trace_id: str | None = None, kind: str | None = None,
                  judge_kind: str | None = None, since: datetime | None = None,
                  limit: Annotated[int, Query(ge=1, le=500)] = 100):
    rows = await _db(request.app.state.store.list, project.slug, trace_id=trace_id, kind=kind, judge_kind=judge_kind,
                     since=since, limit=limit)
    content = ("value", "reasons", "comment", "correction", "expected_sources", "context", "environment",
               "created_at", "updated_at", "scores_sent_at")
    return {"feedback": [{
        "target": {k: r[k] for k in ("trace_id", "observation_id", "session_id") if r[k]}, "kind": r["kind"],
        "judge": {"kind": r["judge_kind"], "id": r["judge_id"]}, **{k: r[k] for k in content}} for r in rows]}


@app.get("/v1/schema")
async def own_schema(project=Depends(caller)):
    return {"project": project.slug, **project.schema, "judges": schema.JUDGES, "limits": {
        "comment": schema.COMMENT_MAX, "correction": schema.CORRECTION_MAX, "expected_sources": schema.SOURCES_MAX}}


@app.get("/live")
async def live():
    return {"status": "alive"}


@app.get("/health")
async def health(request: Request):
    await _db(request.app.state.store.ping)
    return {"status": "ok"}
