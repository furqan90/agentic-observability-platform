"""``setup()``: one call that gives a service the platform's logging (docs/PLAN_request_logs_and_debug.md §2b).

    from agentic_observability_sdk import setup

    setup(service="my-agent", app=app, log_dir="/app/logs")                        # a FastAPI service
    setup(service="my-api", app=app, log_dir="/app/logs", trust_incoming_traceparent=True)
    setup(service="my-worker", celery_app=celery_app, log_dir="/app/logs")         # a Celery worker

What it sets up, replacing whatever handlers the process had (``replace_handlers=False`` keeps them, SDK 0.8.0:
for a service with its own log files; those keep their own format and get none of the filters below):

* **Levels.** The root logger at the baseline: ``level=`` or ``LOG_LEVEL`` (default INFO). Noisy libraries
  (``urllib3``, ``httpcore``, ``httpx``, ``openai``, ``kombu``, ``celery`` ...) held at WARNING, plus
  ``quiet_loggers``. A DEBUG window (``<log_dir>/log-level.json``) raises loggers without a restart.
* **Console** (stdout, ``docker logs``): plain text with the trace id, fixed at the baseline, so a DEBUG
  window never reaches container output.
* **File** (``<log_dir>/<service>.log``): JSON lines, every level the loggers produce, rotated daily or at
  ``file_max_mb``, gzipped, kept ``keep_days``. Only with a ``log_dir`` (argument or ``LOG_DIR``).
* **OTLP** (to the Collector, then Loki): INFO and above, when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set.
* **On every handler:** the platform's redaction and the trace id; a start-up self-test of the redaction
  (``log.redaction_failed`` at WARNING if it fails).
* **Uvicorn:** its server log (start-up, start-up failure, crashes) goes through these handlers; its access
  log is switched off (it prints query strings; ``http.request`` replaces it).
* **Unhandled exceptions** in any thread are logged at CRITICAL before the default handling.
* **``app=``** (FastAPI / Starlette): the request middleware, outermost (``http.py``).
* **``celery_app=``**: Celery keeps its hands off the root logger, and task loggers flow through the above.

It never raises: anything that can't be set up (an unwritable folder, no endpoint) is skipped and the
service runs with the rest. Calling it again only adds a new ``app`` / ``celery_app``.
"""

from __future__ import annotations

import atexit
import logging
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .levels import LevelWatcher
from .logfiles import CONSOLE_FORMAT, DailyRotatingFile, JsonLinesFormatter, TraceIdFilter
from .redaction import RedactionFilter, self_test

__all__ = ["Observability", "annotate", "flush", "record_io", "setup", "NOISY_LOGGERS"]

# httpx's own INFO line ("HTTP Request: GET <full URL>") prints query strings, which can hold a user's question;
# httpx2 (httpx's next major version, already pulled in by langsmith and Starlette 1.x) logs under its own name.
NOISY_LOGGERS = ("urllib3", "httpcore", "httpx", "httpx2", "openai", "anthropic", "langsmith", "kombu", "celery",
                 "amqp", "botocore", "s3transfer", "asyncio", "multipart", "watchfiles", "hpack", "PIL")

log = logging.getLogger("agentic_observability_sdk")


@dataclass
class Observability:
    service: str
    baseline: int
    log_dir: "Path | None"
    shipping: bool
    redaction_ok: bool
    watcher: "LevelWatcher | None" = None
    handlers: list = field(default_factory=list)
    apps: list = field(default_factory=list)
    kept: list = field(default_factory=list)       # the application's own handlers, with replace_handlers=False


_state: "Observability | None" = None
_lock = threading.Lock()


def _level(value) -> int:
    if isinstance(value, int):
        return value
    name = str(value or "INFO").strip().upper()
    level = logging.getLevelName(name)
    return level if isinstance(level, int) else logging.INFO


def _filters(handler: logging.Handler, service: str) -> logging.Handler:
    handler.addFilter(TraceIdFilter(service))
    handler.addFilter(RedactionFilter())
    return handler


def setup(service: str, *, app=None, celery_app=None, trust_incoming_traceparent: bool = False,
          log_dir: "str | os.PathLike | None" = None, quiet_loggers: Iterable[str] = (),
          level: "str | int | None" = None, console: bool = True, file_max_mb: int = 50, keep_days: int = 7,
          level_poll_seconds: float = 5.0, replace_handlers: bool = True) -> Observability:
    """Set up logging for this process (see the module docstring). Returns what was set up.

    ``replace_handlers=False`` (SDK 0.8.0): the root logger's existing handlers stay and the SDK only adds its own,
    for a service with its own log files (usually with ``console=False`` and no ``log_dir``). Kept handlers get
    none of the SDK's filters: their output is unchanged, so they are not redacted. Celery's start-up keeps them
    too. The root level and the noisy loggers' levels are still set (pass ``level=`` to keep yours). Like the rest
    of the process-wide set-up, only the first call decides.
    """
    global _state
    with _lock:
        if _state is None:
            _state = _setup_process(service, log_dir=log_dir, quiet_loggers=quiet_loggers, level=level,
                                    console=console, file_max_mb=file_max_mb, keep_days=keep_days,
                                    level_poll_seconds=level_poll_seconds, replace_handlers=replace_handlers)
        state = _state
    if app is not None and app not in state.apps:
        try:
            from .http import install_middleware

            install_middleware(app, trust_incoming_traceparent=trust_incoming_traceparent)
            state.apps.append(app)
        except Exception as exc:
            log.warning("observability.middleware_failed", extra={"error": str(exc)[:200]})
    if celery_app is not None and celery_app not in state.apps:
        _wire_celery(celery_app, state)
        state.apps.append(celery_app)
    return state


def _setup_process(service, *, log_dir, quiet_loggers, level, console, file_max_mb, keep_days,
                   level_poll_seconds, replace_handlers=True) -> Observability:
    os.environ.setdefault("OTEL_SERVICE_NAME", service)     # one name in files, console, Loki and Grafana
    baseline = _level(level if level is not None else os.environ.get("LOG_LEVEL"))
    folder = log_dir if log_dir is not None else os.environ.get("LOG_DIR") or None
    folder = Path(folder) if folder else None

    root = logging.getLogger()
    keep = [h for h in root.handlers if type(h).__module__.startswith("opentelemetry")]
    kept = [] if replace_handlers else [h for h in root.handlers if h not in keep]
    for h in list(root.handlers):
        if h not in kept:
            root.removeHandler(h)
    root.setLevel(baseline)

    handlers: list[logging.Handler] = []
    if console:
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(baseline)
        ch.setFormatter(logging.Formatter(CONSOLE_FORMAT))
        handlers.append(_filters(ch, service))
    if folder is not None:
        try:
            fh = DailyRotatingFile(folder / f"{service}.log", max_bytes=file_max_mb * 1024 * 1024,
                                   keep_days=keep_days)
            fh.setFormatter(JsonLinesFormatter())
            handlers.append(_filters(fh, service))
        except OSError as exc:
            print(f"[observability] log files off: {folder} isn't writable ({exc})", file=sys.stderr)
            folder = None
    for h in handlers + keep:
        if h not in root.handlers:
            root.addHandler(h)

    shipping = False
    try:
        from .logs import init_logging

        shipping = init_logging()            # INFO+ over OTLP, redacted; a no-op without an endpoint
    except Exception:
        pass

    for name in NOISY_LOGGERS + tuple(quiet_loggers):
        logging.getLogger(name).setLevel(logging.WARNING)
    # The SDK's own events (http.request, log.level_changed ...) stay visible under a stricter baseline.
    log.setLevel(min(baseline, logging.INFO))
    _wire_uvicorn()
    _wire_excepthooks()

    watcher = None
    if folder is not None:
        try:
            watcher = LevelWatcher(folder / "log-level.json", interval=level_poll_seconds).start()
        except Exception:
            watcher = None

    ok = self_test()
    if not ok:
        log.warning("log.redaction_failed")
    atexit.register(flush)
    return Observability(service=service, baseline=baseline, log_dir=folder, shipping=bool(shipping),
                         redaction_ok=ok, watcher=watcher, handlers=handlers, kept=kept)


def _wire_uvicorn() -> None:
    """Uvicorn's server log through the root handlers; its access log off (query strings: users' text)."""
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            lg.removeHandler(h)
        lg.propagate = True
    access = logging.getLogger("uvicorn.access")
    for h in list(access.handlers):
        access.removeHandler(h)
    access.propagate = False
    access.disabled = True


def _wire_excepthooks() -> None:
    crash = logging.getLogger("agentic_observability_sdk.crash")
    previous = sys.excepthook

    def excepthook(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            crash.critical("unhandled.exception", exc_info=(exc_type, exc, tb))
        previous(exc_type, exc, tb)

    sys.excepthook = excepthook
    previous_thread = threading.excepthook

    def thread_excepthook(args):
        if args.exc_type is not SystemExit:
            crash.critical("unhandled.exception", exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
                           extra={"thread_name": getattr(args.thread, "name", "")})
        previous_thread(args)

    threading.excepthook = thread_excepthook


def _wire_celery(celery_app, state: Observability) -> None:
    """Celery replaces the root logger's handlers at worker start unless told not to; its task loggers
    don't propagate by default. Both are fixed here, and the handlers re-checked after Celery's set-up."""
    try:
        celery_app.conf.worker_hijack_root_logger = False
        from celery import signals

        def reinstall(logger=None, **_):
            root = logging.getLogger()
            for h in state.handlers + state.kept:       # the application's own handlers too (replace_handlers=False)
                if h not in root.handlers:
                    root.addHandler(h)
            if logger is not None and logger is not root:
                for h in list(logger.handlers):
                    logger.removeHandler(h)
                logger.propagate = True

        signals.after_setup_logger.connect(reinstall, weak=False)
        signals.after_setup_task_logger.connect(reinstall, weak=False)
    except Exception as exc:
        log.warning("observability.celery_wiring_failed", extra={"error": str(exc)[:200]})


def annotate(**metadata) -> bool:
    """Attach *metadata* to the current trace step (the innermost open LangFuse observation). Best-effort:
    returns False, never raises, when tracing is off or nothing is open. Ids, counts, short values; any text
    you add here lands in LangFuse, never in logs."""
    try:
        from .tracer import get_tracer

        get_tracer().update_current_span(metadata=metadata)
        return True
    except Exception:
        return False


def record_io(*, input=None, output=None) -> bool:
    """Write the current trace step's *input* and/or *output* (SDK 0.8.0). ``None`` leaves that one as it is.

    For steps decorated with ``capture_input=False`` / ``capture_output=False`` (or under ``TRACE_CAPTURE_IO=false``)
    whose input or output may still be recorded once the application has chosen what goes: a summary, ids, text it
    is allowed to keep. Unlike ``annotate()``, this is the step's input/output, which LangFuse's evaluators and
    datasets use. Best-effort: returns False, never raises, when tracing is off or no step is open.

    With ``capture_output`` on, the decorator writes the return value as the output when the function returns, which
    replaces an output written here: use ``output=`` on steps with capture off. Size is the caller's decision; the
    platform's Collector still masks emails, keys and tokens in what is written.
    """
    if input is None and output is None:
        return False
    try:
        from .tracer import _set_current_io

        return _set_current_io(input, output)
    except Exception:
        return False


def record_llm_call(model: str, input_tokens: int, output_tokens: int, *, cost_usd: float | None = None,
                    cache_read_tokens: int = 0, cache_write_tokens: int = 0, agent: str | None = None,
                    provider: str | None = None, duration_s: float | None = None, name: str | None = None,
                    input=None, output=None) -> bool:
    """Record one LLM call the SDK doesn't wrap: a CLI (``claude -p``), plain HTTP, an unwrapped client (SDK 0.8.0).

    Call it after the call returns, inside the traced step that made it. It adds:

    - a child span of that step with OpenTelemetry's ``gen_ai.*`` attributes: model, tokens and, when given, cost.
      LangFuse shows it as a generation; without ``cost_usd`` LangFuse prices it from its own table (models it
      knows only). ``duration_s`` backdates the span's start so it shows how long the call took;
    - Grafana's token and cost counters (``record_usage()``); cost is left out when ``cost_usd`` is None.

    Token counts don't overlap, as Anthropic's API and the Claude CLI report them: ``input_tokens`` is the input
    neither read from nor written to the prompt cache, and the two cache counts come on top. (OpenAI's
    ``prompt_tokens`` already includes its cached tokens: pass ``prompt_tokens - cached_tokens``.)

    ``input`` / ``output`` (SDK 0.8.0, P7) are the call's prompt and response, shown on the generation itself, where
    LangFuse's generation view, playground and evaluators look for them; ``None`` records none. A string goes as it
    is, anything else as JSON. Only pass what the application may keep: as with ``record_io()``, the SDK doesn't
    decide, and the platform's Collector masks emails, keys and tokens in what is written.

    Never raises. Returns True when the span was recorded; False outside a traced step (the counters are still
    recorded) or when a value isn't a non-negative number (nothing is recorded).
    """
    try:
        input_tokens, output_tokens = int(input_tokens), int(output_tokens)
        cache_read_tokens, cache_write_tokens = int(cache_read_tokens or 0), int(cache_write_tokens or 0)
        cost = None if cost_usd is None else float(cost_usd)
        duration = None if duration_s is None else float(duration_s)
        if min(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens) < 0 or (cost or 0) < 0:
            return False
        model = str(model)
    except Exception:
        return False
    input_total = input_tokens + cache_read_tokens + cache_write_tokens
    try:
        from .metrics import record_usage

        record_usage(agent or os.environ.get("OTEL_SERVICE_NAME", "agent"), model, input_total, output_tokens, cost)
    except Exception:
        pass
    try:
        from .tracer import _record_llm_span

        return _record_llm_span(model=model, provider=provider, input_total=input_total, output_tokens=output_tokens,
                                cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                cost_usd=cost, duration_s=duration, name=name, input=input, output=output)
    except Exception:
        return False


def flush(timeout_millis: int = 5000) -> None:
    """Push queued log records out now (before a short-lived process exits)."""
    try:
        from .logs import flush_logging

        flush_logging(timeout_millis)
    except Exception:
        pass
    for h in (_state.handlers if _state else []):
        try:
            h.flush()
        except Exception:
            pass


def _reset_for_tests() -> None:
    """Forget the process's set-up (tests only)."""
    global _state
    with _lock:
        if _state and _state.watcher:
            _state.watcher.stop()
        for h in (_state.handlers if _state else []):
            logging.getLogger().removeHandler(h)
            h.close()
        _state = None
