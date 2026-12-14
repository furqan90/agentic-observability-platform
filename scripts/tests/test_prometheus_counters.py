"""Prometheus counts a counter's first value (1.3.1).

A new series used to begin at its first value, which increase() and rate() never count. Since SDK 0.8.0 every
forked worker is a new series, so an application with few LLM calls showed about $0 on Agent Ops' cost panel while
its counters held the real total. The fix has two halves and neither works alone: the flag that stores a 0 at a
counter's start time, and a protobuf scrape of the Collector, the only format in which the Collector sends that
start time. Checked live on 2026-12-15: two 0.25 calls in a new series gave increase() 0.36 without the fix, 0.52
with it (0.50, extrapolated).

Run from repo root:  pytest scripts/tests
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _compose_service(name: str) -> dict:
    compose = yaml.safe_load((ROOT / "docker-compose" / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"][name]


def _scrape_job(name: str) -> dict:
    config = yaml.safe_load((ROOT / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    return next(job for job in config["scrape_configs"] if job["job_name"] == name)


def test_prometheus_stores_a_zero_at_each_counters_start():
    assert "--enable-feature=created-timestamp-zero-ingestion" in _compose_service("prometheus")["command"]


def test_the_collector_is_scraped_in_protobuf_first():
    protocols = _scrape_job("otel-collector").get("scrape_protocols") or []
    assert protocols[:1] == ["PrometheusProto"], protocols
    # The text formats stay as fallbacks, so a Collector that can't serve protobuf is still scraped.
    assert "PrometheusText0.0.4" in protocols


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's merge tags (!reset, !override) as their plain values."""


_ComposeLoader.add_multi_constructor(
    "!", lambda loader, suffix, node: loader.construct_object(
        yaml.MappingNode("tag:yaml.org,2002:map", node.value) if isinstance(node, yaml.MappingNode)
        else yaml.SequenceNode("tag:yaml.org,2002:seq", node.value) if isinstance(node, yaml.SequenceNode)
        else yaml.ScalarNode("tag:yaml.org,2002:str", node.value), deep=True))


def test_the_vm_layout_keeps_the_base_command():
    vm = yaml.load((ROOT / "docker-compose" / "docker-compose.vm.yml").read_text(encoding="utf-8"),
                   Loader=_ComposeLoader)
    assert "command" not in vm["services"]["prometheus"], "the VM layout would drop the flag"
