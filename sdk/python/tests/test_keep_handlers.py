"""setup(replace_handlers=False): a service keeps its own log handlers (SDK 0.8.0, P4).

The default still replaces the root logger's handlers. With False the application's handlers stay, unchanged
(none of the SDK's filters), and the SDK only adds its own; Celery's start-up keeps both. Each scenario runs in a
fresh interpreter via test_logs.run(); log shipping goes to an in-memory exporter.
"""

import textwrap

import pytest
from test_logs import run
from test_setup import ENV, scenario

EMAIL = "rami.saadeh@example.com"

# The application's own handler, as tlx-outreach's logging_config sets one up: its own format, writing to a buffer.
APP_HANDLER = """
    app_out = io.StringIO()
    app_handler = logging.StreamHandler(app_out)
    app_handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(app_handler)
    root.setLevel(logging.INFO)
    from agentic_observability_sdk import setup
"""


def with_app_handler(code: str) -> str:
    """The setup PRELUDE, the application's handler, then *code*: each dedented on its own (their indents differ)."""
    return scenario(textwrap.dedent(APP_HANDLER) + textwrap.dedent(code))


def test_by_default_the_applications_handlers_are_replaced():
    out = run(with_app_handler("""
        setup("svc-k1", console=False, level_poll_seconds=3600)
        logging.getLogger("app").info("after setup")
        done({"kept": app_handler in logging.getLogger().handlers, "app_out": app_out.getvalue()})
    """), ENV)
    assert out == {"kept": False, "app_out": ""}


def test_replace_handlers_false_keeps_them_unchanged_and_still_ships():
    out = run(with_app_handler(f"""
        state = setup("svc-k2", console=False, replace_handlers=False, level_poll_seconds=3600)
        logging.getLogger("app").info("contact {EMAIL} enriched")
        aos_logs.flush_logging()
        done({{"kept": app_handler in logging.getLogger().handlers,
               "app_filters": len(app_handler.filters),
               "app_out": app_out.getvalue(),
               "shipped": [r["body"] for r in recs(mem)],
               "state_kept": len(state.kept)}})
    """), ENV)
    assert out["kept"] is True and out["state_kept"] == 1
    assert out["app_filters"] == 0                                      # no SDK filter added to it
    assert f"[INFO] app: contact {EMAIL} enriched" in out["app_out"]    # its own format, not redacted
    assert any("enriched" in body for body in out["shipped"])
    assert not any(EMAIL in body for body in out["shipped"])             # what is shipped is redacted


def test_the_tlx_configuration_adds_only_log_shipping():
    """console=False, no log_dir, replace_handlers=False: the application's handlers plus the OTLP handler."""
    out = run(with_app_handler("""
        before = list(logging.getLogger().handlers)
        state = setup("svc-k3", console=False, replace_handlers=False, level_poll_seconds=3600)
        after = logging.getLogger().handlers
        added = [type(h).__module__ for h in after if h not in before]
        done({"added": added, "sdk_handlers": len(state.handlers), "app_first": after[0] is app_handler})
    """), ENV)
    assert out["sdk_handlers"] == 0                                     # no console, no file
    assert len(out["added"]) == 1 and out["added"][0].startswith("opentelemetry")
    assert out["app_first"] is True


def test_calling_setup_again_adds_nothing_twice():
    out = run(with_app_handler("""
        setup("svc-k4", console=False, replace_handlers=False, level_poll_seconds=3600)
        count = len(logging.getLogger().handlers)
        setup("svc-k4", console=False, replace_handlers=False)
        setup("svc-k4")                                                  # only the first call decides
        done({"same": len(logging.getLogger().handlers) == count,
              "kept": app_handler in logging.getLogger().handlers})
    """), ENV)
    assert out == {"same": True, "kept": True}


def test_celery_start_up_keeps_the_applications_handlers_too():
    pytest.importorskip("celery")
    out = run(with_app_handler("""
        from celery import Celery, signals
        app = Celery("t")
        setup("svc-k5", celery_app=app, console=False, replace_handlers=False, level_poll_seconds=3600)
        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)                                        # as Celery's own set-up would
        signals.after_setup_logger.send(sender=None, logger=root)
        logging.getLogger("app.tasks").warning("task.failed")
        done({"kept": app_handler in root.handlers, "app_out": app_out.getvalue()})
    """), ENV)
    assert out["kept"] is True
    assert "[WARNING] app.tasks: task.failed" in out["app_out"]
