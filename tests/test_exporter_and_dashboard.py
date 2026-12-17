"""Tests for PrometheusExporter, Starlette /metrics + /health, and Grafana dashboard."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from prometheus_client.parser import text_string_to_metric_families
from starlette.testclient import TestClient

from powerbench_mcp.config import PowerbenchConfig
from powerbench_mcp.drivers.base import BaseDriver
from powerbench_mcp.engine import TelemetryEngine
from powerbench_mcp.exporter import PrometheusExporter, create_metrics_app
from powerbench_mcp.models import DataQuality, Device, Rack, RackRollup, Site, TelemetryReading

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_PATH = REPO_ROOT / "dashboards" / "grafana-sustainability.json"


class _HangingDriver(BaseDriver):
    driver_name = "linux_host"

    def __init__(self) -> None:
        self.calls = 0

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        self.calls += 1
        await asyncio.sleep(5.0)
        raise AssertionError("Should not complete in scrape path")


def _parse_metrics(body: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    parsed: dict[str, list[tuple[dict[str, str], float]]] = {}
    for family in text_string_to_metric_families(body):
        parsed[family.name] = [(dict(s.labels), float(s.value)) for s in family.samples]
    return parsed


def test_exporter_health_and_all_required_gauges_with_labels(tmp_path: Path) -> None:
    engine = TelemetryEngine(mock=True, audit_log_path=tmp_path / "audit.jsonl")
    exporter = PrometheusExporter()
    app = create_metrics_app(exporter, engine)
    client = TestClient(app)

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert health_resp.json() == {
        "status": "UP",
        "service": "powerbench-mcp",
        "mode": "mock",
        "devices": 6,
    }

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert metrics_resp.headers["content-type"].startswith("text/plain; version=0.0.4")

    families = _parse_metrics(metrics_resp.text)
    required_gauges = {
        "powerbench_watts",
        "powerbench_phase_amps",
        "powerbench_ups_runtime_seconds",
        "powerbench_temp_celsius",
        "powerbench_co2e_grams_per_hour",
        "powerbench_data_quality_score",
        "powerbench_rack_pue_ratio",
    }
    assert required_gauges <= set(families.keys())

    watts_samples = families["powerbench_watts"]
    assert watts_samples
    for labels, _ in watts_samples:
        assert set(labels.keys()) == {
            "site",
            "rack",
            "device_id",
            "device_type",
            "power_role",
            "sensor",
            "quality",
        }

    phase_samples = families["powerbench_phase_amps"]
    assert len(phase_samples) == 6  # 3 phases each on pdu-raritan-01 & pdu-sentry-01
    for labels, _ in phase_samples:
        assert set(labels.keys()) == {
            "site",
            "rack",
            "device_id",
            "device_type",
            "phase",
            "quality",
        }

    ups_samples = families["powerbench_ups_runtime_seconds"]
    assert len(ups_samples) == 1
    assert ups_samples[0][0]["device_id"] == "ups-apc-01"
    assert ups_samples[0][1] == pytest.approx(2820.0)

    for labels, _ in families["powerbench_temp_celsius"]:
        assert set(labels.keys()) == {
            "site",
            "rack",
            "device_id",
            "device_type",
            "sensor",
            "quality",
        }

    for labels, _ in families["powerbench_co2e_grams_per_hour"]:
        assert set(labels.keys()) == {
            "site",
            "rack",
            "device_id",
            "device_type",
            "power_role",
            "quality",
        }

    pue_racks = {labels["rack"] for labels, _ in families["powerbench_rack_pue_ratio"]}
    assert pue_racks == {"rack-a1", "rack-b1"}


def test_exporter_stale_label_eviction_across_quality_transitions(tmp_path: Path) -> None:
    engine = TelemetryEngine(mock=True, audit_log_path=tmp_path / "audit.jsonl")
    exporter = PrometheusExporter()
    app = create_metrics_app(exporter, engine)
    client = TestClient(app)

    def _raritan_qualities(metric_name: str, families: dict[str, Any]) -> set[str]:
        return {
            labels["quality"]
            for labels, _ in families[metric_name]
            if labels.get("device_id") == "pdu-raritan-01"
        }

    # 1. Baseline: quality="1"
    f1 = _parse_metrics(client.get("/metrics").text)
    for m in (
        "powerbench_watts",
        "powerbench_phase_amps",
        "powerbench_temp_celsius",
        "powerbench_co2e_grams_per_hour",
    ):
        assert _raritan_qualities(m, f1) == {"1"}

    # 2. Fault snmp_timeout_fallback: transitions pdu-raritan-01 -> quality="5" (no stale "1")
    assert engine.simulator is not None
    engine.simulator.inject_fault("snmp_timeout_fallback")
    f2 = _parse_metrics(client.get("/metrics").text)
    for m in (
        "powerbench_watts",
        "powerbench_phase_amps",
        "powerbench_temp_celsius",
        "powerbench_co2e_grams_per_hour",
    ):
        assert _raritan_qualities(m, f2) == {"5"}

    # 3. Reset: transitions pdu-raritan-01 back -> quality="1" (no stale "5")
    engine.simulator.inject_fault("reset")
    f3 = _parse_metrics(client.get("/metrics").text)
    for m in (
        "powerbench_watts",
        "powerbench_phase_amps",
        "powerbench_temp_celsius",
        "powerbench_co2e_grams_per_hour",
    ):
        assert _raritan_qualities(m, f3) == {"1"}


def test_live_mode_metrics_serves_cached_snapshot_nonblocking(tmp_path: Path) -> None:
    cfg = PowerbenchConfig(
        site=Site(site_id="s1", name="DC"),
        racks=[Rack(rack_id="r1", site_id="s1", name="R1")],
        devices=[
            Device(
                device_id="host-1",
                site_id="s1",
                rack_id="r1",
                name="Host 1",
                device_type="linux_host",
                driver="linux_host",
                capabilities=["measure_power"],
            )
        ],
        audit_log_path=tmp_path / "audit.jsonl",
    )
    hanging = _HangingDriver()
    engine = TelemetryEngine(config=cfg, mock=False, drivers={"linux_host": hanging})
    exporter = PrometheusExporter()

    reading = TelemetryReading(
        device_id="host-1",
        site_id="s1",
        rack_id="r1",
        device_type="linux_host",
        power_role="it_load",
        watts=145.0,
        temp_c=40.0,
        carbon_intensity_gco2_kwh=320.0,
        quality_score=int(DataQuality.DERIVED),
        protocol_used="linux_rapl",
    )
    rollup = RackRollup(
        rack_id="r1",
        site_id="s1",
        total_it_watts=145.0,
        total_facility_watts=185.6,
        pue_estimate=1.28,
        carbon_intensity_gco2_kwh=320.0,
        estimated_co2e_kg_hr=0.059392,
        min_quality_score=7,
    )
    exporter.refresh([reading], [rollup])

    app = create_metrics_app(exporter, engine)
    client = TestClient(app)

    start = time.monotonic()
    resp = client.get("/metrics")
    elapsed = time.monotonic() - start

    assert resp.status_code == 200
    assert elapsed < 0.1
    assert hanging.calls == 0
    families = _parse_metrics(resp.text)
    assert families["powerbench_watts"][0][1] == pytest.approx(145.0)


def test_grafana_dashboard_schema_datasource_and_promql() -> None:
    if not DASHBOARD_PATH.is_file():
        pytest.skip("dashboards/grafana-sustainability.json not created yet (M4)")

    raw = DASHBOARD_PATH.read_text(encoding="utf-8")
    dash = json.loads(raw)

    assert dash["uid"] == "powerbench-sustainability"
    assert dash["schemaVersion"] >= 39
    assert dash["refresh"] == "15s"
    assert dash["editable"] is True

    panels = dash.get("panels", [])
    assert len(panels) >= 9

    all_exprs: list[str] = []
    for panel in panels:
        ds = panel.get("datasource")
        if ds is not None:
            assert ds == {"type": "prometheus", "uid": "Prometheus"}
        for target in panel.get("targets", []):
            if target.get("datasource") is not None:
                assert target["datasource"] == {"type": "prometheus", "uid": "Prometheus"}
            if "expr" in target:
                all_exprs.append(str(target["expr"]))
        if panel.get("type") == "table":
            options = panel.get("options", {})
            assert options.get("sortBy") == [{"displayName": "Time", "desc": True}]

    joined = "\n".join(all_exprs)
    for metric in (
        "powerbench_watts",
        "powerbench_phase_amps",
        "powerbench_ups_runtime_seconds",
        "powerbench_temp_celsius",
        "powerbench_co2e_grams_per_hour",
    ):
        assert metric in joined
    assert 'power_role="distribution"' in joined
