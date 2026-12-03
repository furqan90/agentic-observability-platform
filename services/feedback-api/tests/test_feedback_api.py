"""feedback-api against a real Postgres and a fake LangFuse.

FEEDBACK_TEST_DSN: a Postgres the tests may create a database in (they drop and recreate "feedback_test").
Run with PYTHONPATH=services/feedback-api:sdk/python; tests/run.sh does it all in throwaway containers.
"""

import base64
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest

DSN = os.environ.get("FEEDBACK_TEST_DSN")
if not DSN:
    pytest.skip("FEEDBACK_TEST_DSN isn't set", allow_module_level=True)

TRACE, TRACE2 = "4bf92f3577b34da6a3ce929d0e0e4736", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
KEY_A, KEY_A2, KEY_B = "a" * 40, "n" * 40, "b" * 40
AUTH_A = base64.b64encode(b"pk-a:sk-a").decode()
REGISTRY = """
langfuse_endpoint: {url}/api/public/otel
default_project: alpha
projects:
  alpha:
    auth_env: AUTH_ALPHA
    feedback:
      kinds:
        user_feedback: {{type: boolean, reasons: [Incomplete, Wrong], reason_score: feedback_reason}}
        rating: {{type: numeric, min: 1, max: 5}}
        failed_step: {{type: categorical, values: [query, retrieval]}}
      context_keys: [sources, stage]
  beta:
    feedback:
  gamma: {{}}
"""


class LangFuse:
    """Scores as LangFuse keeps them: merged by id (a field left out keeps its old value); a delete is accepted at once and carried out later, removing
    whatever has the id by then (`late` = held until run_deletes()); `down` makes every call fail."""

    def __init__(self):
        self.scores, self.calls, self.down, self.auth, self.late, self.held = {}, [], False, set(), False, []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                fake.calls.append((self.command, self.path))
                fake.auth.add(self.headers.get("Authorization"))
                if fake.down:
                    self.send_response(503)
                elif self.command == "POST":
                    s = json.loads(body)
                    old = fake.scores.get(s["id"], {})
                    fake.scores[s["id"]] = {**old, **s, "metadata": {**old.get("metadata", {}), **s.get("metadata", {})}}
                    self.send_response(200)
                else:
                    fake.held.append(self.path.rsplit("/", 1)[1])
                    if not fake.late:
                        fake.run_deletes()
                    self.send_response(202)
                self.send_header("content-length", "0")
                self.end_headers()
            do_POST = do_DELETE = _do
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def run_deletes(self):
        while self.held:
            self.scores.pop(self.held.pop(), None)

    def by_name(self):
        return sorted((s["name"], s["value"]) for s in self.scores.values())


@pytest.fixture(scope="module")
def langfuse():
    return LangFuse()


@pytest.fixture(scope="module")
def client(langfuse, tmp_path_factory):
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("drop database if exists feedback_test with (force)")
    reg = tmp_path_factory.mktemp("reg") / "projects.yaml"
    reg.write_text(REGISTRY.format(url=langfuse.url))
    os.environ.update(FEEDBACK_REGISTRY=str(reg), AUTH_ALPHA=AUTH_A, FEEDBACK_KEY_ALPHA=f"{KEY_A}, {KEY_A2}",
                      FEEDBACK_KEY_BETA=KEY_B, DEPLOY_ENV="test",
                      FEEDBACK_DATABASE_URL=psycopg.conninfo.make_conninfo(DSN, dbname="feedback_test"))
    from fastapi.testclient import TestClient
    from feedback_api.app import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean(client, langfuse):
    langfuse.down = langfuse.late = False
    langfuse.held.clear()
    with client.app.state.store.pool.connection() as c:
        c.execute("delete from feedback")
    langfuse.scores.clear()
    langfuse.calls.clear()


def vote(client, key=KEY_A, **over):
    body = {"target": {"trace_id": TRACE}, "kind": "user_feedback", "value": False, "reasons": ["Incomplete"],
            "judge": {"kind": "human", "id": "device-1"}, **over}
    return client.post("/v1/feedback", json=body, headers={"Authorization": f"Bearer {key}"})


def listed(client, key=KEY_A, **params):
    r = client.get("/v1/feedback", params=params, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200, r.text
    return r.json()["feedback"]


def settle(client, done, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if done():
            return
        time.sleep(0.05)
    raise AssertionError("not settled")


def all_sent(client):
    with client.app.state.store.pool.connection() as c:
        return c.execute("select count(*) n from feedback where scores_pending").fetchone()["n"] == 0


def due_now(client):
    with client.app.state.store.pool.connection() as c:
        c.execute("update feedback set next_try_at = now() where scores_pending")
    client.app.state.sender.wake()


# ── Storing, replacing, scoring ──────────────────────────────────────────────


def test_a_vote_is_stored_and_becomes_scores_with_the_apps_own_earlier_ids(client, langfuse):
    from agentic_observability_sdk.scores import score_id_for
    r = vote(client, comment="missing a step", context={"sources": 5})
    assert (r.status_code, r.json()) == (201, {"stored": True, "replaced": False})
    settle(client, lambda: all_sent(client))
    assert langfuse.by_name() == [("feedback_reason", "Incomplete"), ("user_feedback", 0)]
    main = langfuse.scores[score_id_for(TRACE, "device-1", "user_feedback")]
    assert (main["traceId"], main["dataType"], main["comment"], main["environment"]) == (TRACE, "BOOLEAN", "missing a step", "test")
    assert score_id_for(TRACE, "device-1", "feedback_reason", "Incomplete") in langfuse.scores
    assert "Basic " + AUTH_A in langfuse.auth
    [row] = listed(client)
    assert row["context"] == {"sources": 5} and row["scores_sent_at"]


def test_a_changed_vote_replaces_and_deletes_dropped_reasons(client, langfuse):
    vote(client, reasons=["Incomplete", "Wrong"])
    settle(client, lambda: all_sent(client))
    r = vote(client, value=True, reasons=[])
    assert (r.status_code, r.json()["replaced"]) == (200, True)
    settle(client, lambda: all_sent(client))
    assert langfuse.by_name() == [("user_feedback", 1)] and len(listed(client)) == 1


def test_a_changed_vote_leaves_no_old_comment_or_reason_in_langfuse(client, langfuse):
    """LangFuse merges: a comment left out would stay, and a metadata list would keep its old entries."""
    vote(client, reasons=["Incomplete"], comment="private words")
    settle(client, lambda: all_sent(client))
    vote(client, value=True, reasons=[])
    settle(client, lambda: all_sent(client))
    [main] = langfuse.scores.values()
    assert main["value"] == 1 and main["comment"] is None and main["metadata"]["reasons"] == ""
    assert not any(isinstance(v, (list, dict)) for v in main["metadata"].values())


def test_an_accepted_delete_is_not_sent_again_when_the_vote_changed_meanwhile(client, langfuse):
    """Each delete takes LangFuse two minutes."""
    from feedback_api import scores
    store, projects = client.app.state.store, client.app.state.projects
    vote(client, reasons=["Incomplete"])
    settle(client, lambda: all_sent(client))
    vote(client, value=True, reasons=[])
    settle(client, lambda: any(c[0] == "DELETE" for c in langfuse.calls) and all_sent(client))
    with store.pool.connection() as c:                     # as if that send were still under way …
        c.execute("update feedback set stale_scores = '[\"gone\"]', scores_pending = true, next_try_at = now() + interval '1 hour'")
        row = c.execute("select * from feedback").fetchone()
    scores.send(projects["alpha"], row)
    with store.pool.connection() as c:                     # … when the vote changes
        c.execute("update feedback set version = version + 1, stale_scores = '[\"gone\", \"new\"]'")
    store.sent(row)
    with store.pool.connection() as c:
        left = c.execute("select stale_scores, scores_pending from feedback").fetchone()
    assert left == {"stale_scores": ["new"], "scores_pending": True}


def test_other_judges_and_kinds_stand_beside_it(client, langfuse):
    vote(client)
    vote(client, judge={"kind": "ci", "id": "device-1"}, kind="failed_step", value="query", reasons=[],
         correction="The HOD approves it.", expected_sources=["7654113305"])
    vote(client, judge={"kind": "ci", "id": "device-1"}, reasons=[])       # same id, another judge kind
    settle(client, lambda: all_sent(client))
    assert len(listed(client)) == 3 and len(langfuse.scores) == 4
    [step] = listed(client, kind="failed_step", trace_id=TRACE, judge_kind="ci")
    assert (step["value"], step["correction"], step["expected_sources"]) == ("query", "The HOD approves it.", ["7654113305"])


def test_spans_and_sessions_can_be_judged(client, langfuse):
    vote(client, target={"trace_id": TRACE, "observation_id": "00f067aa0ba902b7"}, reasons=[])
    vote(client, target={"session_id": "thread-9"}, reasons=[])
    settle(client, lambda: all_sent(client))
    a, b = sorted(langfuse.scores.values(), key=lambda s: "sessionId" in s)
    assert a["observationId"] == "00f067aa0ba902b7" and b["sessionId"] == "thread-9" and "traceId" not in b


def test_withdrawing_deletes_the_scores_then_the_record(client, langfuse):
    vote(client, comment="x")
    settle(client, lambda: all_sent(client))
    ident = {"target": {"trace_id": TRACE}, "kind": "user_feedback", "judge": {"kind": "human", "id": "device-1"}}
    h = {"Authorization": f"Bearer {KEY_A}"}
    assert client.request("DELETE", "/v1/feedback", json=ident, headers=h).status_code == 200
    assert listed(client) == []
    settle(client, lambda: all_sent(client))
    assert langfuse.scores == {}
    assert client.request("DELETE", "/v1/feedback", json=ident, headers=h).status_code == 404
    assert vote(client).status_code == 201                                   # and it can be given again


def test_a_late_delete_never_removes_what_was_chosen_again(client, langfuse):
    """LangFuse deletes minutes after it says yes (seen live: 263 s)."""
    langfuse.late = True
    for reasons in (["Wrong"], [], ["Wrong"], [], ["Wrong"]):
        vote(client, reasons=reasons)
        settle(client, lambda: all_sent(client))
    langfuse.run_deletes()
    assert langfuse.by_name() == [("feedback_reason", "Wrong"), ("user_feedback", 0)]


def test_withdrawn_then_given_again_survives_the_late_delete_too(client, langfuse):
    langfuse.late = True
    ident = {"target": {"trace_id": TRACE}, "kind": "user_feedback", "judge": {"kind": "human", "id": "device-1"}}
    vote(client, comment="private words")
    settle(client, lambda: all_sent(client))
    client.request("DELETE", "/v1/feedback", json=ident, headers={"Authorization": f"Bearer {KEY_A}"})
    settle(client, lambda: all_sent(client))
    with client.app.state.store.pool.connection() as c:
        [marker] = c.execute("select * from feedback").fetchall()
    assert marker["withdrawn"] and marker["comment"] is None, "the marker keeps no text"
    assert vote(client, value=True, reasons=[]).status_code == 201
    settle(client, lambda: all_sent(client))
    langfuse.run_deletes()
    assert langfuse.by_name() == [("user_feedback", 1)]


def test_a_withdrawn_marker_goes_after_a_day(client):
    vote(client)
    client.request("DELETE", "/v1/feedback", headers={"Authorization": f"Bearer {KEY_A}"}, json={
        "target": {"trace_id": TRACE}, "kind": "user_feedback", "judge": {"kind": "human", "id": "device-1"}})
    settle(client, lambda: all_sent(client))
    with client.app.state.store.pool.connection() as c:
        c.execute("update feedback set updated_at = now() - interval '2 days'")
    client.app.state.store.claim_due()
    with client.app.state.store.pool.connection() as c:
        assert c.execute("select count(*) n from feedback").fetchone()["n"] == 0


# ── LangFuse down; overtaken sends; many at once ─────────────────────────────


def test_langfuse_down_never_reaches_the_caller_and_is_retried(client, langfuse):
    from agentic_observability_sdk.testing import capture_logs
    langfuse.down = True
    with capture_logs() as records:
        assert vote(client).status_code == 201
        settle(client, lambda: [r for r in records if r.getMessage() == "feedback.score_failed"])
    [warning] = [r for r in records if r.getMessage() == "feedback.score_failed"]
    assert (warning.trace_id, warning.http_status, warning.project) == (TRACE, 503, "alpha")
    assert not all_sent(client) and listed(client)[0]["scores_sent_at"] is None
    time.sleep(0.3)
    assert len(langfuse.calls) == 1, "it waits before trying again"
    langfuse.down = False
    due_now(client)
    settle(client, lambda: all_sent(client))
    assert len(langfuse.scores) == 2


def test_a_reason_dropped_while_langfuse_was_down_is_still_deleted(client, langfuse):
    vote(client, reasons=["Wrong"])
    settle(client, lambda: all_sent(client))
    langfuse.down = True
    vote(client, reasons=["Incomplete"])
    vote(client, reasons=[])
    langfuse.down = False
    due_now(client)
    settle(client, lambda: all_sent(client))
    assert langfuse.by_name() == [("user_feedback", 0)]


def test_an_overtaken_send_never_marks_the_newer_feedback_sent(client):
    store = client.app.state.store
    client.app.state.sender.stop()
    try:
        vote(client)
        [old] = store.claim_due()
        assert store.claim_due() == [], "claimed rows are leased"
        vote(client, value=True, reasons=[])
        store.sent(old)
        assert not all_sent(client)
    finally:
        from feedback_api import scores
        client.app.state.sender = scores.Sender(store, client.app.state.projects).start()


def test_twenty_first_votes_at_once_make_one_record(client):
    with ThreadPoolExecutor(20) as ex:
        codes = list(ex.map(lambda i: vote(client, value=bool(i % 2), reasons=[]).status_code, range(20)))
    assert sorted(codes) == [200] * 19 + [201] and len(listed(client)) == 1


# ── Keys and projects ────────────────────────────────────────────────────────


def test_only_a_projects_own_key_works_and_sees_only_its_feedback(client):
    for auth in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {KEY_A}"}, {"Authorization": "Bearer "},
                 {"Authorization": "Bearer ключ".encode()}):
        assert client.get("/v1/feedback", headers=auth).status_code == 401
        assert client.post("/v1/feedback", json={}, headers=auth).status_code == 401
    vote(client)
    assert listed(client, KEY_B) == [] and len(listed(client, KEY_A2)) == 1, "a rotated-in second key works"
    vote(client, key=KEY_B, reasons=[])
    assert len(listed(client, KEY_A)) == 1 and len(listed(client, KEY_B)) == 1


def test_each_project_has_its_own_schema(client):
    get = lambda k: client.get("/v1/schema", headers={"Authorization": f"Bearer {k}"}).json()
    assert get(KEY_A)["project"] == "alpha" and set(get(KEY_A)["kinds"]) == {"user_feedback", "rating", "failed_step"}
    assert set(get(KEY_B)["kinds"]) == {"user_feedback", "rating"}, "an empty feedback: block means the defaults"
    assert "key" not in json.dumps(get(KEY_A)).lower().replace("context_keys", "")


# ── What is refused, and what is logged ──────────────────────────────────────


@pytest.mark.parametrize("over, says", [
    ({"kind": "nope"}, "kind must be"), ({"value": 1}, "true or false"), ({"reasons": ["Other"]}, "reasons must be"),
    ({"reasons": [{}]}, "reasons must be"), ({"comment": "x" * 2001}, "over 2000"), ({"comment": 5}, "must be text"),
    ({"comment": "a\x00b"}, "must be text"),
    ({"kind": "rating", "value": 6, "reasons": []}, "from 1 to 5"), ({"kind": "rating", "value": True, "reasons": []}, "a number"),
    ({"kind": "failed_step", "value": "x", "reasons": []}, "one of query"),
    ({"kind": "failed_step", "value": ["query"], "reasons": []}, "one of query"),
    ({"target": {"trace_id": "xyz"}}, "32 lowercase"), ({"target": {"trace_id": "0" * 32}}, "32 lowercase"),
    ({"target": {}}, "target must be"), ({"judge": {"kind": "human", "id": "a b"}}, "judge needs"),
    ({"judge": {"kind": "robot", "id": "x"}}, "judge needs"), ({"context": {"other": 1}}, "only: sources"),
    ({"context": {"stage": "who approves the note?"}}, "never free text"), ({"context": {"sources": [1]}}, "never free text"),
    ({"project": "beta"}, "unknown fields"), ({"environment": "langfuse-x"}, "environment"),
])
def test_what_doesnt_fit_the_schema_is_refused_with_a_reason(client, over, says):
    r = vote(client, **over)
    assert r.status_code == 422 and says in r.json()["detail"], r.text
    assert listed(client) == []


def test_odd_bodies(client):
    h = {"Authorization": f"Bearer {KEY_A}"}
    assert client.post("/v1/feedback", content=b"not json", headers=h).status_code == 422
    assert client.post("/v1/feedback", content=b"[1]", headers=h).status_code == 422
    assert client.post("/v1/feedback", content=b"x" * 70000, headers=h).status_code == 413


def test_the_line_joins_the_judged_trace_and_never_carries_the_texts(client):
    from agentic_observability_sdk.testing import assert_no_text, capture_logs
    with capture_logs() as records:
        r = client.post("/v1/feedback", headers={"Authorization": f"Bearer {KEY_A}", "traceparent": f"00-{TRACE2}-00f067aa0ba902b7-01"},
                        json={"target": {"trace_id": TRACE}, "kind": "user_feedback", "value": False, "reasons": ["Wrong"],
                              "judge": {"kind": "human", "id": "device-1"}, "comment": "private words",
                              "correction": "secret answer", "context": {"sources": 3}})
    assert r.status_code == 201
    [line] = [x for x in records if x.getMessage() == "feedback.received"]
    assert line.trace_id == TRACE and (line.kind, line.value, line.ctx_sources, line.comment_chars) == ("user_feedback", False, 3, 13)
    [req] = [x for x in records if x.getMessage() == "http.request"]
    assert req.trace_id == TRACE2, "the request itself stays in its caller's trace"
    assert_no_text(records, "private words", "secret answer", KEY_A)


def test_a_dead_database_says_try_again(client, monkeypatch):
    def down(*a, **k):
        raise psycopg.OperationalError("server closed the connection")
    monkeypatch.setattr(client.app.state.store, "put", down)
    r = vote(client)
    assert r.status_code == 503 and "Try again" in r.json()["detail"]


def test_live_needs_no_database_and_health_does(client, monkeypatch):
    def down(*a, **k):
        raise psycopg.OperationalError("server closed the connection")
    assert client.get("/health").status_code == 200
    monkeypatch.setattr(client.app.state.store, "ping", down)
    assert client.get("/live").json() == {"status": "alive"}
    assert client.get("/health").status_code == 503


@pytest.fixture
def plain_user():
    """A database user with no special rights, and a database it owns. Its name is one we wouldn't create."""
    def drop(c):
        c.execute('drop database if exists "own-feedback" with (force)')
        c.execute("drop role if exists plain")
    with psycopg.connect(DSN, autocommit=True) as c:
        drop(c)
        c.execute("create role plain login password 'plain' nosuperuser nocreatedb")
        c.execute('create database "own-feedback" owner plain')
        c.execute("revoke connect on database postgres from public")
        yield lambda db: psycopg.conninfo.make_conninfo(DSN, user="plain", password="plain", dbname=db)
        c.execute("grant connect on database postgres to public")
        drop(c)


def test_an_existing_database_needs_no_right_to_create_one(plain_user):
    from feedback_api.store import Store, ensure_database
    dsn = plain_user("own-feedback")
    for _ in range(2):                                                # a first start, then a restart
        ensure_database(dsn)
        store = Store(dsn)
        store.ping()
        store.pool.close()


def test_a_missing_database_is_created_or_the_error_says_what_to_do(plain_user):
    from feedback_api.store import ensure_database
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("grant connect on database postgres to public")
        with pytest.raises(RuntimeError, match="may not create it"):
            ensure_database(plain_user("not_there"))
        with pytest.raises(ValueError, match="must name an existing database"):
            ensure_database(plain_user("Not-There"))
        ensure_database(psycopg.conninfo.make_conninfo(DSN, dbname="made_here"))
        assert c.execute("select 1 from pg_database where datname = 'made_here'").fetchone()
        c.execute("drop database made_here with (force)")


def test_a_wrong_password_is_not_taken_for_a_missing_database(plain_user):
    from feedback_api.store import ensure_database
    with pytest.raises(psycopg.OperationalError, match="password"):
        ensure_database(psycopg.conninfo.make_conninfo(plain_user("own-feedback"), password="wrong"))


# ── The registry, and the SDK's client ───────────────────────────────────────


@pytest.mark.parametrize("block", [
    {"kind": {}}, {"kinds": {}}, {"kinds": {"Bad Name": {"type": "boolean"}}}, {"kinds": {"a": {"type": "text"}}},
    {"kinds": {"a": {"type": "categorical"}}}, {"kinds": {"a": {"type": "numeric", "min": 5, "max": 1}}},
    {"kinds": {"a": {"type": "boolean", "values": ["x"]}}}, {"kinds": {"a": {"type": "boolean", "reasons": ["x", "x"]}}},
    {"kinds": {"a": {"type": "boolean", "reasons": ["x"], "reason_score": "a"}}}, {"context_keys": ["Bad Key"]},
])
def test_a_wrong_registry_block_is_refused_at_start(block):
    from feedback_api import schema
    with pytest.raises(schema.SchemaError):
        schema.load("p", block)


def test_weak_or_shared_keys_are_refused_at_start():
    from feedback_api import config, schema
    two = "projects: {a: {feedback: }, b: {feedback: }}"
    for env in ({"FEEDBACK_KEY_A": "short"}, {"FEEDBACK_KEY_A": KEY_A, "FEEDBACK_KEY_B": KEY_A}):
        with pytest.raises(schema.SchemaError) as e:
            config.load_projects(two, env)
        assert KEY_A not in str(e.value)


def test_the_sdk_client_against_the_real_service(client, monkeypatch):
    import uvicorn
    from agentic_observability_sdk import FeedbackRefused, send_feedback, withdraw_feedback
    server = uvicorn.Server(uvicorn.Config(client.app, host="127.0.0.1", port=8097, lifespan="off", log_config=None))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    settle(client, lambda: server.started)
    what = dict(target={"trace_id": TRACE}, kind="user_feedback", judge={"kind": "human", "id": "d1"})
    try:
        monkeypatch.setenv("FEEDBACK_API_URL", "http://127.0.0.1:8097/")
        monkeypatch.setenv("FEEDBACK_KEY", KEY_A)
        assert send_feedback(value=True, **what).replaced is False
        assert send_feedback(value=False, reasons=["Wrong"], **what).replaced is True
        with pytest.raises(FeedbackRefused) as e:
            send_feedback(value="yes", **what)
        assert e.value.status == 422 and "true or false" in e.value.message
        withdraw_feedback(**what)
        monkeypatch.setenv("FEEDBACK_KEY", "wrong")
        with pytest.raises(FeedbackRefused) as e:
            send_feedback(value=True, **what)
        assert e.value.status == 401
    finally:
        server.should_exit = True
        t.join(5)
    with pytest.raises(FeedbackRefused) as e:
        send_feedback(value=True, **what)
    assert e.value.status == 503
