"""
LangFuse tracer -- the ONLY module allowed to import ``langfuse``.

Reads LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_HOST and
LANGFUSE_PROJECT from env.
If we ever leave LangFuse, we rewrite this one file -- not N agents.
"""

import os
import warnings
from functools import lru_cache

from langfuse import Langfuse, get_client, observe, propagate_attributes  # sole langfuse import point

# The project lookup lives in project.py (no langfuse import), re-exported here for existing callers.
from .project import PROJECT_ATTR, PROJECT_ENV, get_project  # noqa: F401
from .resource import build_resource


def _make_collector_exporter():
    """Return an OTLPSpanExporter aimed at the Collector, or None.

    When OTEL_EXPORTER_OTLP_ENDPOINT is set (pointing at the Collector on :4318),
    returns an exporter that routes ALL spans through the Collector:
        PII redaction -> LangFuse (traces + evals)
        spanmetrics  -> Prometheus -> Grafana (RED metrics)

    When OTEL_EXPORTER_OTLP_ENDPOINT is unset (local dev without a Collector),
    returns None -- LangFuse falls back to its direct path. Acceptable for
    local development; never for production (no PII redaction, no spanmetrics).

    In LangFuse v4, passing span_exporter= to Langfuse() sets the global OTel
    TracerProvider with that exporter, so context propagation still works.
    """
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return None
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    return OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")


def _make_project_tracer_provider(project: str, environment: str):
    """Build and register a global TracerProvider whose Resource carries
    ``tl.project`` -- the attribute the Collector's routing connector reads.

    Langfuse's own provider exposes no hook for extra resource attributes, so
    when a project is set we build the provider ourselves, mirroring what
    Langfuse would set (environment, release, sample rate), and hand it to
    Langfuse(tracer_provider=...).

    Returns None (and warns) if another library already registered a global
    TracerProvider: its Resource cannot be changed after the fact. In that case
    set OTEL_RESOURCE_ATTRIBUTES=tl.project=<slug> before that library starts.
    """
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

    if not isinstance(otel_trace.get_tracer_provider(), otel_trace.ProxyTracerProvider):
        warnings.warn(
            f"A global OpenTelemetry TracerProvider is already registered, so "
            f"{PROJECT_ATTR}={project!r} cannot be added to its resource and traces "
            f"will go to the default project. Set "
            f"OTEL_RESOURCE_ATTRIBUTES={PROJECT_ATTR}={project} instead.",
            stacklevel=3,
        )
        return None

    # The shared Resource (service.name, host.name, tl.project, ...: resource.py), the same one logs and
    # metrics use, plus what Langfuse's own provider would set.
    attrs = {
        PROJECT_ATTR: project,
        "langfuse.environment": environment,      # mirrors Langfuse's own provider
    }
    release = os.environ.get("LANGFUSE_RELEASE")
    if release:
        attrs["langfuse.release"] = release

    sample_rate = float(os.environ.get("LANGFUSE_SAMPLE_RATE", 1.0))
    sampler = TraceIdRatioBased(sample_rate) if sample_rate < 1 else None

    provider = TracerProvider(resource=build_resource(attrs), sampler=sampler)
    otel_trace.set_tracer_provider(provider)
    return provider


@lru_cache(maxsize=1)
def get_tracer() -> "Langfuse":
    """Initialise LangFuse + OTel. Idempotent -- safe to call multiple times.

    Call once at agent startup:
        from agentic_observability_sdk import get_tracer
        get_tracer()

    Trace path (when OTEL_EXPORTER_OTLP_ENDPOINT is set):
        @trace_agent -> Collector :4318
                         -> PII redaction -> LangFuse (traces + evals)
                         -> spanmetrics   -> Prometheus -> Grafana (RED)

    Trace path (when OTEL_EXPORTER_OTLP_ENDPOINT is unset -- local dev only):
        @trace_agent -> LangFuse directly on LANGFUSE_HOST
        (no PII redaction, no spanmetrics -- acceptable without a Collector)

    Project selection (Collector path): LANGFUSE_PROJECT=<slug> stamps the
    ``tl.project`` resource attribute and the Collector routes the spans to
    that Langfuse project; unset/unknown -> the platform's default project.
    On the direct path the project is whichever one LANGFUSE_PUBLIC_KEY
    belongs to.
    """
    environment = os.environ.get("DEPLOY_ENV", "local")
    project = get_project()
    tracer_provider = _make_project_tracer_provider(project, environment) if project else None

    Langfuse(
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"],
        secret_key=os.environ["LANGFUSE_SECRET_KEY"],
        host=os.environ.get("LANGFUSE_HOST", "http://localhost:3000"),
        environment=environment,
        span_exporter=_make_collector_exporter(),
        tracer_provider=tracer_provider,
    )

    from .metrics import init_metrics
    init_metrics()

    return get_client()


def shutdown() -> None:
    """Flush and shut down all telemetry providers cleanly.

    Call at process exit in CLI tools, scripts, or serverless handlers to
    ensure buffered spans and metrics are flushed before the process dies.

        import atexit
        from agentic_observability_sdk import shutdown
        atexit.register(shutdown)
    """
    try:
        get_client().flush()
    except Exception:
        pass

    # Flush + shut down OTel trace provider (spans in BatchSpanProcessor buffer)
    try:
        from opentelemetry import trace as otel_trace
        provider = otel_trace.get_tracer_provider()
        if hasattr(provider, "shutdown"):
            provider.shutdown()
    except Exception:
        pass

    # Flush + shut down the log pipeline (init_logging), so the last lines before exit are sent
    try:
        from .logs import shutdown_logging
        shutdown_logging()
    except Exception:
        pass

    # Flush + shut down OTel metric provider (cost/token counters)
    try:
        from opentelemetry import metrics as otel_metrics
        provider = otel_metrics.get_meter_provider()
        if hasattr(provider, "shutdown"):
            provider.shutdown()
    except Exception:
        pass


def get_langchain_handler():
    """Return a LangFuse callback handler bound to the current trace context.

    Pass this to any LangChain model invocation so the exact messages
    (system prompt, human, tool messages) and the raw LLM response are
    recorded as child observations inside the current @trace_agent span:

        from agentic_observability_sdk import get_langchain_handler

        @trace_agent(name="my-agent")
        def run(input: str) -> str:
            handler = get_langchain_handler()
            result = llm.invoke(messages, config={"callbacks": [handler]})
            return result.content

    Or bind once on the model so every call is captured automatically:

        handler = get_langchain_handler()
        llm = ChatOpenAI(...).with_config({"callbacks": [handler]})

    Must be called AFTER get_tracer() -- i.e. after LangFuse is initialised.
    Requires: pip install "agentic-observability-sdk[langchain]"
    """
    try:
        from langfuse.langchain import CallbackHandler
        return CallbackHandler()
    except ImportError as exc:
        raise ImportError(
            "LangChain integration requires the langchain package.\n"
            'Run: pip install "agentic-observability-sdk[langchain]"'
        ) from exc


def get_openai_client(**kwargs):
    """Return a LangFuse-instrumented OpenAI client.

    Drop-in replacement for ``openai.OpenAI(**kwargs)``. Every
    ``client.chat.completions.create()`` call is automatically recorded as a
    LangFuse generation observation -- exact messages, model, token counts,
    finish reason -- nested under the current ``@trace_agent`` span.

    Requires the openai package:
        pip install "agentic-observability-sdk[openai]"

    Usage:
        from agentic_observability_sdk import get_openai_client

        client = get_openai_client()   # replaces openai.OpenAI()

        @trace_agent(name="my-agent")
        def run(messages):
            return client.chat.completions.create(
                model="gpt-4o", messages=messages
            ).choices[0].message.content

    Must be called after get_tracer() so LangFuse is initialised.
    Pass any kwargs accepted by openai.OpenAI() (api_key, base_url, etc.).
    """
    try:
        from langfuse.openai import OpenAI
        return OpenAI(**kwargs)
    except ImportError as exc:
        raise ImportError(
            "OpenAI integration requires the openai package.\n"
            'Run: pip install "agentic-observability-sdk[openai]"'
        ) from exc


def get_anthropic_client(**kwargs):
    """Return an auto-instrumented Anthropic client via OpenInference.

    LangFuse does not ship a ``langfuse.anthropic`` wrapper. The supported
    path is OpenInference's ``AnthropicInstrumentor``, which monkey-patches
    the ``anthropic`` SDK at process level so every ``client.messages.create()``
    call is auto-recorded -- exact messages, model, token counts, stop reason.

    This function instruments once (idempotent) and returns a plain
    ``anthropic.Anthropic(**kwargs)`` instance:

        from agentic_observability_sdk import get_anthropic_client

        client = get_anthropic_client()   # replaces anthropic.Anthropic()

        @trace_agent(name="my-agent")
        def run(messages: list) -> str:
            return client.messages.create(
                model="claude-sonnet-4-6", messages=messages, max_tokens=1024
            ).content[0].text

    Requires: pip install "agentic-observability-sdk[anthropic]"

    Alternative -- OpenAI-compatible endpoint (no extra install):
        client = get_openai_client(
            api_key=os.environ["ANTHROPIC_API_KEY"],
            base_url="https://api.anthropic.com/v1",
        )
    Trade-off: OpenAI-compat path omits Claude-specific features (extended
    thinking, native vision formats).
    """
    try:
        from openinference.instrumentation.anthropic import AnthropicInstrumentor
        import anthropic as _anthropic
        AnthropicInstrumentor().instrument()   # idempotent
        return _anthropic.Anthropic(**kwargs)
    except ImportError as exc:
        raise ImportError(
            "Anthropic auto-instrumentation requires openinference-instrumentation-anthropic.\n"
            'Run: pip install "agentic-observability-sdk[anthropic]"'
        ) from exc


# Cross-agent / cross-service context (CONTRACT.md §6) lives in propagation.py (no langfuse import), so services
# that only log can use it; re-exported here for existing callers. restore_propagation_context attaches the
# context since 0.4.1 (it used to extract and discard it); trace_context() also detaches it.
from .propagation import get_propagation_headers, restore_propagation_context, trace_context  # noqa: E402,F401


# ── Input/output capture (SDK 0.8.0) ────────────────────────────────────────────────────────────────────────────
CAPTURE_ENV = "TRACE_CAPTURE_IO"
_LANGFUSE_CAPTURE_ENV = "LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED"
_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")


def _capture_default() -> "bool | None":
    """The process default from TRACE_CAPTURE_IO, or None when it is unset (LangFuse's own variable then decides).

    A value that is neither true nor false turns capture **off**, with a warning: a typo in a setting meant to keep
    personal data out of traces must not leave capture on.
    """
    raw = os.environ.get(CAPTURE_ENV)
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value not in _FALSE:
        warnings.warn(f"{CAPTURE_ENV}={raw!r} is neither true nor false: input/output capture is OFF.",
                      stacklevel=4)
    return False


def _capture_flags(capture_input: "bool | None", capture_output: "bool | None") -> "tuple[bool | None, bool | None]":
    """What observe() gets for one decorated function. Precedence: the decorator's argument, then
    TRACE_CAPTURE_IO, then LangFuse's own variable, then on. None hands the decision to LangFuse (its variable,
    else on). Resolved when the function is decorated, as LangFuse resolves its own variable."""
    default = _capture_default()
    return (capture_input if capture_input is not None else default,
            capture_output if capture_output is not None else default)


def _set_current_io(input, output) -> bool:
    """The LangFuse part of ``record_io()``: the current step's input and/or output (None = leave as is).

    False, writing nothing, when no step is open. Kept here, the one module that knows LangFuse, so that a vendor-
    neutral form (input/output as attributes LangFuse maps, if it maps any) replaces it without touching callers.
    """
    from opentelemetry import trace as otel_trace

    if not otel_trace.get_current_span().is_recording():
        return False
    get_tracer().update_current_span(input=input, output=output)
    return True


# ── An LLM call the SDK doesn't wrap (SDK 0.8.0) ────────────────────────────────────────────────────────────────
# LangFuse's own field for a cost the caller already knows. OpenTelemetry has no cost attribute; without this
# LangFuse prices the call from its own table (only for models it knows). Remove when LangFuse reads a standard one.
_LANGFUSE_COST = "langfuse.observation.cost_details"
# LangFuse's fields for an observation's input and output, the ones its own update_current_span() writes (P7). The
# generation is a plain OpenTelemetry span, not one LangFuse's client opened, so they are set as attributes here.
# OpenTelemetry's gen_ai.input.messages / gen_ai.output.messages are still in development and LangFuse doesn't map
# them; switch when both settle.
_LANGFUSE_INPUT = "langfuse.observation.input"
_LANGFUSE_OUTPUT = "langfuse.observation.output"


def _io_attribute(value) -> "str | None":
    """As LangFuse serialises input/output: a string as it is, anything else as JSON. None when it can't be."""
    import json

    if value is None or isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:
        return None


def _record_llm_span(*, model: str, provider: "str | None", input_total: int, output_tokens: int,
                     cache_read_tokens: int, cache_write_tokens: int, cost_usd: "float | None",
                     duration_s: "float | None", name: "str | None", input=None, output=None) -> bool:
    """The span part of ``record_llm_call()``: a CHILD span of the current step, carrying OpenTelemetry's
    ``gen_ai.*`` attributes, which LangFuse turns into a generation (model, usage, cost).

    A child, not the current span: LangFuse ignores ``gen_ai.*`` on a span its ``observe()`` opened (the SDK's
    decorators), and setting the type afterwards doesn't change it (spike on LangFuse 3.178, 2026-12-08).
    ``input_total`` includes cached tokens, as OpenTelemetry defines ``gen_ai.usage.input_tokens``: LangFuse
    subtracts the cache counts from it. False, recording nothing, when no step is open.
    """
    import json
    import time

    from opentelemetry import trace as otel_trace

    if not otel_trace.get_current_span().is_recording():
        return False
    attrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": model,
        "gen_ai.response.model": model,
        "gen_ai.usage.input_tokens": input_total,
        "gen_ai.usage.output_tokens": output_tokens,
    }
    if provider:
        attrs["gen_ai.provider.name"] = provider
        attrs["gen_ai.system"] = provider          # the older name, which CONTRACT.md lists
    if cache_read_tokens:
        attrs["gen_ai.usage.cache_read.input_tokens"] = cache_read_tokens
    if cache_write_tokens:
        attrs["gen_ai.usage.cache_creation.input_tokens"] = cache_write_tokens
    if cost_usd is not None:
        attrs[_LANGFUSE_COST] = json.dumps({"total": cost_usd})
    for key, value in ((_LANGFUSE_INPUT, input), (_LANGFUSE_OUTPUT, output)):
        encoded = _io_attribute(value)
        if encoded is not None:
            attrs[key] = encoded
    end = time.time_ns()
    start = end - int(duration_s * 1e9) if duration_s else end
    span = otel_trace.get_tracer("agentic_observability_sdk").start_span(
        name or f"chat {model}", start_time=start, attributes=attrs)
    span.end(end_time=end)
    return True


# Re-export langfuse helpers so decorators.py never imports langfuse directly.
# This keeps the "one langfuse import file" rule intact.
_observe = observe
_get_client = get_client
_propagate_attributes = propagate_attributes
