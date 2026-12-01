"""observability.setup(): handlers, levels, the DEBUG window, uvicorn, crashes, a traced request, Celery (PLAN §2b).

Each scenario runs in a fresh interpreter (OpenTelemetry's providers and the logging set-up are global), via
test_logs.run(), and prints a JSON result. No network: an in-memory OTLP exporter.

Run from sdk/python:  pytest tests
"""

import json
import textwrap

import pytest

from test_logs import run

KEY = "sk-" + "C" * 30
TP = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

PRELUDE = """
    import io, pathlib, tempfile, threading
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
    import agentic_observability_sdk.logs as aos_logs
    mem = InMemoryLogRecordExporter()
    aos_logs._make_exporter = lambda endpoint: mem
    tmp = pathlib.Path(tempfile.mkdtemp())
    console = io.StringIO()
    real_stdout, sys.stdout = sys.stdout, console
    def file_lines(name):
        return [json.loads(x) for x in (tmp / name).read_text(encoding="utf-8").splitlines()]
    def done(result):
        sys.stdout = real_stdout
        print(json.dumps(result, default=str))
"""

ENV = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "LOG_LEVEL": "INFO"}


def scenario(code: str) -> str:
    """PRELUDE + *code*, each dedented on its own (their indents differ)."""
    return textwrap.dedent(PRELUDE) + textwrap.dedent(code)


def test_setup_routes_each_level_to_its_place_and_the_window_reaches_files_only():
    out = run(scenario(f"""
        logging.basicConfig(level=logging.DEBUG)                      # an app's old set-up: replaced
        from agentic_observability_sdk import setup
        from agentic_observability_sdk.propagation import trace_context
        state = setup("svc-a", log_dir=tmp, level_poll_seconds=3600)
        assert setup("svc-a") is state                                 # idempotent
        log = logging.getLogger("app.module")
        with trace_context({{"traceparent": "{TP}"}}):
            log.info("turn.done", extra={{"ms": 5, "api_key": "{KEY}"}})
            log.debug("debug before the window")
        logging.getLogger("urllib3").info("noisy library line")
        logging.getLogger("httpx2").info("HTTP Request: GET http://kb/retrieve/ranked?query=noisy library line")
        (tmp / "log-level.json").write_text(json.dumps({{"level": "DEBUG", "loggers": ["app"], "set_by": "test"}}))
        state.watcher.check()
        log.debug("debug in the window with {KEY}")
        log.info("info in the window")
        aos_logs.flush_logging()
        root = logging.getLogger()
        done({{
            "handlers": [type(h).__name__ for h in root.handlers],
            "filters": sorted({{type(f).__name__ for h in root.handlers for f in h.filters}}),
            "file": file_lines("svc-a.log"), "console": console.getvalue(),
            "otlp": [r["body"] for r in recs(mem)], "shipping": state.shipping, "redaction_ok": state.redaction_ok,
            "service_env": os.environ.get("OTEL_SERVICE_NAME"),
        }})
    """), ENV)
    assert "StreamHandler" in out["handlers"] and "DailyRotatingFile" in out["handlers"]
    assert out["handlers"].count("StreamHandler") == 1                     # basicConfig's handler is gone
    assert {"RedactionFilter", "TraceIdFilter"} <= set(out["filters"])
    assert out["shipping"] is True and out["redaction_ok"] is True and out["service_env"] == "svc-a"
    msgs = [r["msg"] for r in out["file"]]
    assert "turn.done" in msgs and "debug before the window" not in msgs and "noisy library line" not in msgs
    assert "debug in the window with sk-<redacted>" in msgs and "info in the window" in msgs
    done = next(r for r in out["file"] if r["msg"] == "turn.done")
    assert done["trace_id"] == TP.split("-")[1] and done["api_key"] == "<redacted>" and done["service"] == "svc-a"
    changed = next(r for r in out["file"] if r["msg"] == "log.level_changed")
    assert changed["window_level"] == "DEBUG" and changed["set_by"] == "test"
    assert "debug in the window" not in out["console"]                    # console stays at the baseline
    assert f"[{TP.split('-')[1]}] turn.done" in out["console"] and KEY not in out["console"]
    assert "info in the window" in out["otlp"] and not any("debug" in b for b in out["otlp"])


def test_uvicorn_server_lines_flow_through_and_its_access_log_is_off():
    out = run(scenario("""
        uv = logging.getLogger("uvicorn.error")                         # as uvicorn's dictConfig leaves them
        uv.addHandler(logging.StreamHandler(io.StringIO())); uv.propagate = False
        acc = logging.getLogger("uvicorn.access")
        acc.addHandler(logging.StreamHandler(io.StringIO())); acc.propagate = False
        from agentic_observability_sdk import setup
        setup("svc-b", log_dir=tmp, level_poll_seconds=3600)
        logging.getLogger("uvicorn.error").info("Application startup complete.")
        logging.getLogger("uvicorn.access").info('127.0.0.1 - "GET /retrieve/ranked?query=secret question HTTP/1.1" 200')
        done({"file": [r["msg"] for r in file_lines("svc-b.log")], "access_disabled": acc.disabled,
              "uv_handlers": len(uv.handlers), "uv_propagate": uv.propagate})
    """), ENV)
    assert "Application startup complete." in out["file"]
    assert not any("secret question" in m for m in out["file"])
    assert out["access_disabled"] is True and out["uv_handlers"] == 0 and out["uv_propagate"] is True


def test_an_unhandled_thread_exception_is_logged_critical():
    out = run(scenario(f"""
        from agentic_observability_sdk import setup
        setup("svc-c", log_dir=tmp, level_poll_seconds=3600)
        def boom():
            raise RuntimeError("worker died with token={KEY}")
        t = threading.Thread(target=boom, name="bg-worker"); t.start(); t.join()
        rec = [r for r in file_lines("svc-c.log") if r["msg"] == "unhandled.exception"]
        done({{"rec": rec}})
    """), ENV)
    [rec] = out["rec"]
    assert rec["level"] == "CRITICAL" and rec["thread_name"] == "bg-worker"
    assert "RuntimeError" in rec["exc"] and KEY not in json.dumps(rec)


def test_a_traced_turn_becomes_the_requests_trace_header_and_line():
    pytest.importorskip("fastapi")
    out = run(scenario("""
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        import agentic_observability_sdk.tracer as tracer
        spans = InMemorySpanExporter()
        tracer._make_collector_exporter = lambda: spans
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from agentic_observability_sdk import get_tracer, setup, trace_agent
        client_lf = get_tracer()
        app = FastAPI()

        @trace_agent(name="advisor")
        def chat_turn(message):
            logging.getLogger("app.agent").info("turn.done", extra={"chars": len(message)})
            return "answer"

        @app.post("/chat")
        def chat(body: dict):
            return {"answer": chat_turn(body["message"])}

        setup("svc-d", app=app, log_dir=tmp, level_poll_seconds=3600)
        r = TestClient(app).post("/chat", json={"message": "a private question"},
                                 headers={"traceparent": "00-" + "f" * 32 + "-" + "e" * 16 + "-01"})
        client_lf.flush()
        s = [x for x in spans.get_finished_spans() if x.name == "advisor"][0]
        lines = file_lines("svc-d.log")
        done({"header": r.headers.get("traceparent"), "trace_id": format(s.context.trace_id, "032x"),
              "req": [x for x in lines if x["msg"] == "http.request"],
              "turn": [x["trace_id"] for x in lines if x["msg"] == "turn.done"]})
    """), ENV)
    assert out["header"].split("-")[1] == out["trace_id"] != "f" * 32     # the turn's, not the browser's
    [req] = out["req"]
    assert req["trace_id"] == out["trace_id"] and req["route"] == "/chat" and req["status"] == 200
    assert out["turn"] == [out["trace_id"]]
    assert "private question" not in json.dumps(out["req"])


def test_celery_keeps_off_the_root_logger_and_task_loggers_flow_through():
    pytest.importorskip("celery")
    out = run(scenario("""
        from celery import Celery, signals
        from agentic_observability_sdk import setup
        app = Celery("t")
        state = setup("svc-e", celery_app=app, log_dir=tmp, level_poll_seconds=3600)
        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)                                        # as Celery's own set-up would
        task_logger = logging.getLogger("celery.task")
        task_logger.addHandler(logging.StreamHandler(io.StringIO())); task_logger.propagate = False
        signals.after_setup_logger.send(sender=None, logger=root)
        signals.after_setup_task_logger.send(sender=None, logger=task_logger)
        logging.getLogger("app.tasks").warning("task.failed")
        done({"hijack": app.conf.worker_hijack_root_logger, "file": [r["msg"] for r in file_lines("svc-e.log")],
              "task_propagate": task_logger.propagate, "task_handlers": len(task_logger.handlers)})
    """), ENV)
    assert out["hijack"] is False and "task.failed" in out["file"]
    assert out["task_propagate"] is True and out["task_handlers"] == 0


def test_setup_never_raises_when_files_cant_be_written():
    out = run(scenario("""
        blocker = tmp / "not-a-dir"
        blocker.write_text("x")
        from agentic_observability_sdk import setup
        state = setup("svc-f", log_dir=blocker / "logs", level_poll_seconds=3600)
        logging.getLogger("app").info("still logging")
        done({"log_dir": str(state.log_dir), "watcher": state.watcher is None,
              "console": "still logging" in console.getvalue()})
    """), ENV)
    assert out == {"log_dir": "None", "watcher": True, "console": True}


def test_annotate_is_a_quiet_no_op_without_tracing():
    out = run("""
        from agentic_observability_sdk import annotate
        print(json.dumps({"ok": annotate(search_source="model", round=1)}))
    """, {"LANGFUSE_PUBLIC_KEY": ""})
    assert out["ok"] in (True, False)            # never raises; True only when a step is open to annotate


def test_otel_logs_exporter_none_keeps_logs_local():
    out = run(scenario("""
        from agentic_observability_sdk import setup
        state = setup("svc-g", log_dir=tmp, level_poll_seconds=3600)
        logging.getLogger("app").info("local only")
        done({"shipping": state.shipping, "file": [r["msg"] for r in file_lines("svc-g.log")]})
    """), {**ENV, "OTEL_LOGS_EXPORTER": "none"})
    assert out == {"shipping": False, "file": ["local only"]}
