# feedback-api

Feedback on any trace, for every application on the platform. A person, an agent, an evaluator, a CI job or a
business outcome registers a judgement against a trace. The service then:

- checks it against the project's own schema;
- stores it (sending it again replaces it);
- writes a `feedback.received` line in Loki **under the judged trace**, with sizes and codes but never the texts;
- creates, replaces and deletes the LangFuse scores in the background, and keeps trying while LangFuse is down.

Your application keeps its own buttons and its own `/feedback` route. Nothing else.

## Connect an application

1. **Register the project.** In `otel/projects.yaml`, give it a `feedback:` block. Empty means the default kinds:
   `user_feedback` (true/false, with five reasons) and `rating` (1–5).
2. **Give it a key:** `openssl rand -hex 32`, set as `FEEDBACK_KEY_<SLUG>` where the service runs
   (`otel/langfuse-projects.env`, the default project's too). Two keys, separated by a
   comma, work at once while you rotate one.
3. **Restart the service:** `docker compose up -d feedback-api`.
4. **On the application's server,** set `FEEDBACK_API_URL` and `FEEDBACK_KEY`, then:

```python
from agentic_observability_sdk import FeedbackRefused, send_feedback

result = send_feedback(
    target={"trace_id": answer.trace_id},               # looked up by your server, never sent by the browser
    kind="user_feedback", value=False, reasons=["Incomplete"], comment=comment,
    judge={"kind": "human", "id": device_id},           # an opaque id: the same judge again replaces the vote
    context={"sources": 5})                             # only keys the project allows
```

Without the SDK, it's one HTTP call:

```bash
curl -X POST "$FEEDBACK_API_URL/v1/feedback" -H "Authorization: Bearer $FEEDBACK_KEY" -H "content-type: application/json" \
  -d '{"target": {"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"}, "kind": "rating", "value": 4,
       "judge": {"kind": "ci", "id": "nightly-eval"}}'
```

**The key is a secret and stays on your server.** A browser must not have it: it can write to and read all of the
project's feedback.

## A project's schema

```yaml
projects:
  my-project:
    feedback:
      kinds:
        user_feedback:                     # the kind's name is the LangFuse score's name
          type: boolean                    # boolean, numeric or categorical
          reasons: [Incomplete, Wrong]     # optional, several may be chosen
          reason_score: feedback_reason    # the reasons' score name; default <kind>_reason
        rating: {type: numeric, min: 1, max: 5}
        review_verdict: {type: categorical, values: [correct, partly, wrong]}
      context_keys: [sources, truncated]   # facts an app may attach: numbers, true/false, short codes
```

`python scripts/gen-collector-config.py --check` validates it. `GET /v1/schema` returns it, so a UI can build the right
controls.

## The API

| Call | What |
|---|---|
| `POST /v1/feedback` | Store (201) or replace (200). One record per target, kind and judge |
| `DELETE /v1/feedback` | Withdraw: body with `target`, `kind`, `judge`. Its scores are deleted |
| `GET /v1/feedback` | The project's feedback: `trace_id`, `kind`, `judge_kind`, `since`, `limit` (at most 500) |
| `GET /v1/schema` | The project's kinds, reasons and limits |
| `GET /live` | The process answers. For a liveness check: a database that is down doesn't need a restart |
| `GET /health` | The database answers too. For a readiness check |

- **`target`:** `{trace_id}`, `{trace_id, observation_id}` (one step) or `{session_id}`.
- **`judge.kind`:** `human`, `agent`, `evaluator`, `ci` or `outcome`.
- **Also optional:** `comment` (2,000 characters), `correction` (the right answer, 4,000), `expected_sources` (up to 20
  ids), `environment` (the trace's own, so LangFuse's filter shows them together).
- **Answers:** 401 no valid key; 413 over 64 KB; 422 doesn't fit the schema, and says why; 503 try again. **LangFuse
  being down is never an error for you.**

## Good to know

- **Its database:** `FEEDBACK_DATABASE_URL`. If it doesn't exist, the service creates it, when the user may. Otherwise
  create it yourself, owned by that user: the service makes its own table in it and needs no other right.
- **LangFuse applies deletes minutes late** (263 seconds measured). A withdrawn vote or dropped reason stays visible
  until then. An id that was deleted is never reused, so a late delete can't remove something chosen again.
- **LangFuse's API hides scores whose trace it doesn't have.** The score is there once the trace arrives.
- **Where it's reachable:** on the stack's network and, on a VM, the `telemetry` network, as `http://feedback-api:8000`.
  Locally also on `127.0.0.1:8030`. It isn't published further: put it behind the TLS ingress first.
- **There is no rate limit yet.** A key holder can send as much as it likes.
- **Its image:** `ghcr.io/furqan90/feedback-api:<version>`, public, published for every release tag by
  `ci/release-image.sh` (Jenkins: `ci/Jenkinsfile.release`). The compose file names its own release's image.
  To run a checkout's own code instead, as a development machine does, build it in the deploy folder's
  `compose.override.yml`. The local image name keeps it from passing for a published one:

  ```yaml
  services:
    feedback-api:
      build: { context: .., dockerfile: services/feedback-api/Dockerfile }
      image: feedback-api:local
  ```

## Tests

```bash
docker build -f services/feedback-api/Dockerfile -t feedback-api .
bash services/feedback-api/tests/run.sh        # a throwaway Postgres and a fake LangFuse
```
