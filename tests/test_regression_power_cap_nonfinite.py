"""Regression tests for non-finite (NaN / Inf) power cap handling."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from powerbench_mcp.config import PowerbenchConfig
from powerbench_mcp.drivers.linux_host import LinuxHostDriver
from powerbench_mcp.drivers.redfish_bmc import RedfishBmcDriver
from powerbench_mcp.engine import TelemetryEngine
from powerbench_mcp.models import Device, Rack, Site


@pytest.mark.parametrize("bad_watts", [float("nan"), float("inf"), float("-inf")])
async def test_mock_set_power_cap_rejects_nonfinite_without_poisoning_state(
    tmp_path: Path,
    bad_watts: float,
) -> None:
    audit_path = tmp_path / "audit.jsonl"
    engine = TelemetryEngine(mock=True, audit_log_path=audit_path)

    result = await engine.set_power_cap("srv-gpu-01", bad_watts)
    assert result.ok is False
    assert result.audit_id

    records = engine.audit.read_recent(limit=5)
    assert len(records) == 1
    assert records[0].outcome == "denied"
    assert records[0].tool == "set_power_cap"

    # Telemetry and rack rollup must remain valid and readable after rejected call.
    reading = await engine.get_power_telemetry("srv-gpu-01")
    assert reading.power_cap_watts == 4500.0
    rollup = await engine.get_rack_rollup("rack-a1")
    assert rollup.total_it_watts > 0.0
    await engine.close()


@pytest.mark.parametrize("bad_watts", [float("nan"), float("inf"), float("-inf")])
async def test_live_drivers_set_power_cap_rejects_nonfinite_without_overflow(
    tmp_path: Path,
    bad_watts: float,
) -> None:
    rapl_dir = tmp_path / "powercap"
    dom = rapl_dir / "intel-rapl:0"
    dom.mkdir(parents=True)
    (dom / "name").write_text("package-0", encoding="utf-8")
    (dom / "constraint_0_power_limit_uw").write_text("100000000", encoding="utf-8")

    cfg = PowerbenchConfig(
        site=Site(site_id="s1", name="Site 1"),
        racks=[Rack(rack_id="r1", site_id="s1", name="Rack 1")],
        devices=[
            Device(
                device_id="srv-nomax",
                site_id="s1",
                rack_id="r1",
                name="Redfish Server",
                device_type="server",
                driver="redfish_bmc",
                host="bmc.local",
                capabilities=["measure_power", "redfish_power", "power_cap"],
                metadata={"rest_url": "https://bmc.local"},
            ),
            Device(
                device_id="host-nomax",
                site_id="s1",
                rack_id="r1",
                name="Linux Host",
                device_type="linux_host",
                driver="linux_host",
                host="localhost",
                capabilities=["measure_power", "power_cap", "host_rapl"],
                metadata={"rapl_base_path": str(rapl_dir)},
            ),
        ],
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redfish/v1/Chassis":
            return httpx.Response(200, json={"Members": [{"@odata.id": "/redfish/v1/Chassis/1"}]})
        if request.url.path == "/redfish/v1/Chassis/1/Power":
            return httpx.Response(
                200,
                json={"PowerControl": [{"PowerLimit": {"LimitInWatts": 300}}]},
            )
        return httpx.Response(404)

    redfish = RedfishBmcDriver(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    )
    linux = LinuxHostDriver()
    engine = TelemetryEngine(
        config=cfg,
        mock=False,
        drivers={"redfish_bmc": redfish, "linux_host": linux},
        audit_log_path=tmp_path / "live_audit.jsonl",
    )

    try:
        for dev_id in ("srv-nomax", "host-nomax"):
            res = await engine.set_power_cap(dev_id, bad_watts)
            assert res.ok is False
            assert res.audit_id
        records = engine.audit.read_recent(limit=10)
        assert len(records) == 2
        assert all(rec.outcome == "denied" for rec in records)
    finally:
        await engine.close()
