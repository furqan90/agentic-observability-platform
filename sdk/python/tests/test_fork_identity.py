"""Forked workers keep their counters apart (CHANGELOG: under-counted tokens and cost from a forked worker).

Celery prefork and `uvicorn --workers` set the SDK up in a parent and fork. Before OpenTelemetry 1.44 every child
exported under the parent's resource, so its `service.instance.id` was the same for all of them; their cumulative
counters were then one series in Prometheus, and the Collector kept whichever child wrote last (1,000 + 2,000 +
3,000 tokens showed as 3,000). OpenTelemetry 1.44 gives each child its own id after the fork, and the SDK requires
1.44 for it. This test fails on 1.40 to 1.43, which is the point: it is why the floor is where it is.
"""

import json
import os
import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork (Linux, macOS)")

CHILD_TOKENS = (1000, 2000, 3000)

SCRIPT = textwrap.dedent("""
    import json, os, socket, sys
    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

    OUT = sys.argv[1]

    class FileExporter(MetricExporter):
        # What each process exports, with the resource it exports under.
        def __init__(self, *args, **kwargs):
            super().__init__()
        def export(self, metrics_data, timeout_millis=10_000, **kwargs):
            with open(OUT, "a") as f:
                for rm in metrics_data.resource_metrics:
                    for sm in rm.scope_metrics:
                        for m in sm.metrics:
                            if m.name != "agent_tokens_total":
                                continue
                            for dp in m.data.data_points:
                                f.write(json.dumps({
                                    "pid": os.getpid(),
                                    "instance": rm.resource.attributes.get("service.instance.id"),
                                    "type": dict(dp.attributes).get("token.type"),
                                    "value": dp.value,
                                }) + "\\n")
            return MetricExportResult.SUCCESS
        def force_flush(self, timeout_millis=10_000):
            return True
        def shutdown(self, timeout_millis=30_000, **kwargs):
            pass

    import opentelemetry.exporter.otlp.proto.http.metric_exporter as otlp
    otlp.OTLPMetricExporter = FileExporter

    from opentelemetry import metrics as otel_metrics
    from agentic_observability_sdk.metrics import init_metrics, record_usage

    init_metrics()                       # in the parent, as setup() does before Celery forks
    print(json.dumps({"parent_instance": socket.gethostname()}))
    sys.stdout.flush()

    pids = []
    for tokens in %(tokens)r:
        pid = os.fork()
        if pid == 0:
            try:
                record_usage("fork-test", "m", tokens, 0, 0.0)
                otel_metrics.get_meter_provider().force_flush()
            finally:
                os._exit(0)
        pids.append(pid)
    for pid in pids:
        os.waitpid(pid, 0)
""") % {"tokens": CHILD_TOKENS}


def test_each_forked_child_exports_its_counters_under_its_own_instance(tmp_path):
    out = tmp_path / "exports.jsonl"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "LANGFUSE_"))}
    env["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://127.0.0.1:9"     # init_metrics() needs one; never reached
    proc = subprocess.run([sys.executable, "-c", SCRIPT, str(out)], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr[-3000:]
    parent_instance = json.loads(proc.stdout.strip().splitlines()[0])["parent_instance"]

    rows = [json.loads(line) for line in out.read_text().splitlines()]
    inputs = [r for r in rows if r["type"] == "input"]
    by_pid: dict[int, set] = {}
    for r in inputs:
        by_pid.setdefault(r["pid"], set()).add(r["instance"])

    assert len(by_pid) == len(CHILD_TOKENS), rows
    instances = [next(iter(ids)) for ids in by_pid.values() if len(ids) == 1]
    assert len(instances) == len(CHILD_TOKENS), f"a child changed instance mid-run: {by_pid}"
    assert len(set(instances)) == len(CHILD_TOKENS), f"children share an instance (OpenTelemetry < 1.44?): {by_pid}"
    assert parent_instance not in instances

    # What Prometheus would sum: each instance's last cumulative value.
    last = {}
    for r in inputs:
        last[r["instance"]] = r["value"]
    assert sum(last.values()) == sum(CHILD_TOKENS)
