"""Tests for MockFacilitySimulator, TelemetryEngine, and FastMCP 8-tool surface."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx
from fastmcp import Client

from powerbench_mcp.config import CarbonConfig, PowerbenchConfig
from powerbench_mcp.drivers.base import BaseDriver
from powerbench_mcp.drivers.carbon import ELECTRICITY_MAPS_LATEST_URL
from powerbench_mcp.engine import TelemetryEngine
from powerbench_mcp.models import (
    DataQuality,
    Device,
    Rack,
    Site,
    SubComponent,
    TelemetryReading,
    compute_phase_imbalance_pct,
)
from powerbench_mcp.server import create_mcp_server


class _StubLiveDriver(BaseDriver):
    driver_name = "linux_host"

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            watts=150.0,
            quality_score=int(DataQuality.LIVE_DIRECT),
            protocol_used="linux_rapl",
        )


async def test_fastmcp_all_eight_tools_and_list_filters(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    engine = TelemetryEngine(mock=True, audit_log_path=audit_path)
    mcp = create_mcp_server(engine)

    async with Client(mcp) as client:
        tools = await client.list_tools()
        assert {t.name for t in tools} == {
            "list_devices",
            "get_power_telemetry",
            "get_rack_rollup",
            "diagnose_device",
            "set_pdu_outlet_state",
            "set_server_power_state",
            "set_power_cap",
            "inject_fault",
        }

        all_devs = (await client.call_tool("list_devices", {})).data
        assert len(all_devs) == 6

        rack_a1_devs = (await client.call_tool("list_devices", {"rack_id": "rack-a1"})).data
        assert {d["device_id"] for d in rack_a1_devs} == {
            "ups-apc-01",
            "pdu-raritan-01",
            "srv-gpu-01",
            "sw-nexus-01",
        }

        pdus = (await client.call_tool("list_devices", {"device_type": "pdu"})).data
        assert {d["device_id"] for d in pdus} == {"pdu-raritan-01", "pdu-sentry-01"}


async def test_rack_rollup_power_role_precedence_and_pue(tmp_path: Path) -> None:
    engine = TelemetryEngine(mock=True, audit_log_path=tmp_path / "audit.jsonl")
    mcp = create_mcp_server(engine)

    async with Client(mcp) as client:
        # rack-a1 has ups-apc-01 (4200W), pdu-raritan-01 (4180W), srv-gpu-01 (2400W),
        # sw-nexus-01 (380W). Distribution PDU MUST take precedence (4180 W, no double-counting).
        rollup_a1 = (await client.call_tool("get_rack_rollup", {"rack_id": "rack-a1"})).data
        assert rollup_a1["total_it_watts"] == pytest.approx(4180.0)
        expected_pue = 1.0 + 0.28 + (200.0 / 4180.0)
        assert rollup_a1["pue_estimate"] == pytest.approx(expected_pue, rel=1e-3)
        assert rollup_a1["total_facility_watts"] == pytest.approx(4180.0 * expected_pue, rel=1e-3)
        assert rollup_a1["ups_runtime_sec"] == 2820
        assert rollup_a1["phase_amps"] == {"L1": 6.8, "L2": 6.7, "L3": 6.6}
        assert rollup_a1["phase_imbalance_pct"] == pytest.approx(
            compute_phase_imbalance_pct({"L1": 6.8, "L2": 6.7, "L3": 6.6}),
            rel=1e-3,
        )

        # rack-b1 distribution PDU is pdu-sentry-01 (2150 W)
        rollup_b1 = (await client.call_tool("get_rack_rollup", {"rack_id": "rack-b1"})).data
        assert rollup_b1["total_it_watts"] == pytest.approx(2150.0)

    # Without distribution PDU, rollup sums it_load + network and excludes ups
    readings_no_pdu = [
        TelemetryReading(
            device_id="ups-1",
            site_id="site-dc1",
            rack_id="rack-a1",
            device_type="ups",
            power_role="ups",
            watts=5000.0,
            battery_runtime_sec=1200,
            quality_score=9,
            protocol_used="snmp_v2c",
        ),
        TelemetryReading(
            device_id="srv-1",
            site_id="site-dc1",
            rack_id="rack-a1",
            device_type="server",
            power_role="it_load",
            watts=1800.0,
            quality_score=9,
            protocol_used="redfish",
        ),
        TelemetryReading(
            device_id="sw-1",
            site_id="site-dc1",
            rack_id="rack-a1",
            device_type="switch",
            power_role="network",
            watts=350.0,
            quality_score=9,
            protocol_used="nxapi_rest",
        ),
    ]
    no_pdu_rollup = engine.build_rack_rollup("rack-a1", readings_no_pdu, 320.0)
    assert no_pdu_rollup.total_it_watts == pytest.approx(2150.0)
    assert no_pdu_rollup.ups_runtime_sec == 1200


async def test_all_five_fault_scenarios_and_reset(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    engine = TelemetryEngine(mock=True, audit_log_path=audit_path)
    mcp = create_mcp_server(engine)

    async with Client(mcp) as client:
        # 1. mains_failure: runtime countdown 840 -> 810 -> 780
        res1 = (await client.call_tool("inject_fault", {"scenario": "mains_failure"})).data
        assert res1["ok"] is True
        t1 = (await client.call_tool("get_power_telemetry", {"device_id": "ups-apc-01"})).data
        t2 = (await client.call_tool("get_power_telemetry", {"device_id": "ups-apc-01"})).data
        t3 = (await client.call_tool("get_power_telemetry", {"device_id": "ups-apc-01"})).data
        assert t1["ups_output_source"] == "battery"
        assert [
            t1["battery_runtime_sec"],
            t2["battery_runtime_sec"],
            t3["battery_runtime_sec"],
        ] == [
            840,
            810,
            780,
        ]
        assert any(a["code"] == "UPS_ON_BATTERY" for a in t1["alarms"])
        diag_ups = (await client.call_tool("diagnose_device", {"device_id": "ups-apc-01"})).data
        assert diag_ups["healthy"] is False
        assert diag_ups["battery_health"] == "critical"

        # 2. phase_imbalance: >130% imbalance + PHASE_OVERLOAD_L1
        await client.call_tool("inject_fault", {"scenario": "phase_imbalance"})
        pdu_imb = (
            await client.call_tool("get_power_telemetry", {"device_id": "pdu-raritan-01"})
        ).data
        assert pdu_imb["watts"] == pytest.approx(7592.0)
        assert {a["code"] for a in pdu_imb["alarms"]} == {
            "PHASE_OVERLOAD_L1",
            "PHASE_IMBALANCE",
        }
        rollup_imb = (await client.call_tool("get_rack_rollup", {"rack_id": "rack-a1"})).data
        assert rollup_imb["phase_imbalance_pct"] > 130.0

        # 3. ai_gpu_ramp: ~18.1 kW + balanced ~29 A 3-phase
        await client.call_tool("inject_fault", {"scenario": "ai_gpu_ramp"})
        rollup_ai = (await client.call_tool("get_rack_rollup", {"rack_id": "rack-a1"})).data
        assert rollup_ai["total_it_watts"] == pytest.approx(18100.0)
        assert rollup_ai["phase_amps"] == {"L1": 29.1, "L2": 29.0, "L3": 28.9}
        assert rollup_ai["ups_runtime_sec"] == 720
        alarm_codes_ai = {a["code"] for a in rollup_ai["active_alarms"]}
        assert {"AI_WORKLOAD_SURGE", "HIGH_RACK_LOAD"} <= alarm_codes_ai

        # 4. thermal_runaway: >32 C warning & >38 C critical
        await client.call_tool("inject_fault", {"scenario": "thermal_runaway"})
        srv_th = (await client.call_tool("get_power_telemetry", {"device_id": "srv-gpu-01"})).data
        sw_th = (await client.call_tool("get_power_telemetry", {"device_id": "sw-nexus-01"})).data
        pdu_th = (
            await client.call_tool("get_power_telemetry", {"device_id": "pdu-raritan-01"})
        ).data
        assert srv_th["temp_c"] == pytest.approx(39.4)
        assert sw_th["temp_c"] == pytest.approx(35.8)
        assert pdu_th["temp_c"] == pytest.approx(34.2)
        assert any(a["code"] == "THERMAL_CRITICAL" for a in srv_th["alarms"])
        assert any(a["code"] == "THERMAL_WARNING" for a in sw_th["alarms"])

        # 5. snmp_timeout_fallback: quality_score=5, fallback_active=True
        await client.call_tool("inject_fault", {"scenario": "snmp_timeout_fallback"})
        pdu_fb = (
            await client.call_tool("get_power_telemetry", {"device_id": "pdu-raritan-01"})
        ).data
        assert pdu_fb["quality_score"] == int(DataQuality.FALLBACK_PROTOCOL)
        assert pdu_fb["fallback_active"] is True
        assert pdu_fb["protocol_used"] == "snmp_v2c_fallback"
        assert any(a["code"] == "REST_TIMEOUT_SNMP_FALLBACK" for a in pdu_fb["alarms"])

        # 6. reset restores baseline
        await client.call_tool("inject_fault", {"scenario": "reset"})
        pdu_rst = (
            await client.call_tool("get_power_telemetry", {"device_id": "pdu-raritan-01"})
        ).data
        assert pdu_rst["quality_score"] == int(DataQuality.SIMULATED)
        assert pdu_rst["fallback_active"] is False
        assert pdu_rst["watts"] == pytest.approx(4180.0)
        assert pdu_rst["alarms"] == []


async def test_write_tools_capability_guards_and_audit_log(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    engine = TelemetryEngine(mock=True, audit_log_path=audit_path)
    mcp = create_mcp_server(engine)

    async with Client(mcp) as client:
        # Outlet off reduces watts by 300 W and L1 amps by 1.44 A
        out_off = (
            await client.call_tool(
                "set_pdu_outlet_state",
                {"device_id": "pdu-raritan-01", "outlet_id": "1", "state": "off"},
            )
        ).data
        assert out_off["ok"] is True
        assert out_off["new_state"] == "off"
        pdu_after = (
            await client.call_tool("get_power_telemetry", {"device_id": "pdu-raritan-01"})
        ).data
        assert pdu_after["watts"] == pytest.approx(3880.0)
        assert pdu_after["phases"]["L1"]["amps"] == pytest.approx(6.8 - 1.44, abs=1e-2)

        # Outlet cycle leaves state "on" and restores watts/amps
        out_cyc = (
            await client.call_tool(
                "set_pdu_outlet_state",
                {"device_id": "pdu-raritan-01", "outlet_id": "1", "state": "cycle"},
            )
        ).data
        assert out_cyc["ok"] is True
        assert out_cyc["new_state"] == "on"

        # Server power state: shutdown -> 0 W, force_restart -> 2400 W
        srv_off = (
            await client.call_tool(
                "set_server_power_state",
                {"device_id": "srv-gpu-01", "action": "graceful_shutdown"},
            )
        ).data
        assert srv_off["ok"] is True
        assert srv_off["new_state"] == "Off"
        assert (await client.call_tool("get_power_telemetry", {"device_id": "srv-gpu-01"})).data[
            "watts"
        ] == pytest.approx(0.0)

        srv_on = (
            await client.call_tool(
                "set_server_power_state",
                {"device_id": "srv-gpu-01", "action": "force_restart"},
            )
        ).data
        assert srv_on["ok"] is True
        assert srv_on["new_state"] == "On"
        assert (await client.call_tool("get_power_telemetry", {"device_id": "srv-gpu-01"})).data[
            "watts"
        ] == pytest.approx(2400.0)

        # Power cap clamps active watts when below current draw; out-of-range denied
        cap_ok = (
            await client.call_tool("set_power_cap", {"device_id": "srv-gpu-01", "watts": 2000.0})
        ).data
        assert cap_ok["ok"] is True
        srv_capped = (
            await client.call_tool("get_power_telemetry", {"device_id": "srv-gpu-01"})
        ).data
        assert srv_capped["power_cap_watts"] == pytest.approx(2000.0)
        assert srv_capped["watts"] == pytest.approx(2000.0)

        cap_over = (
            await client.call_tool("set_power_cap", {"device_id": "srv-gpu-01", "watts": 9999.0})
        ).data
        assert cap_over["ok"] is False

        # Capability mismatch denials
        bad_outlet = (
            await client.call_tool(
                "set_pdu_outlet_state",
                {"device_id": "srv-gpu-01", "outlet_id": "1", "state": "off"},
            )
        ).data
        assert bad_outlet["ok"] is False

        bad_power = (
            await client.call_tool(
                "set_server_power_state",
                {"device_id": "pdu-raritan-01", "action": "on"},
            )
        ).data
        assert bad_power["ok"] is False

        bad_cap = (
            await client.call_tool("set_power_cap", {"device_id": "sw-nexus-01", "watts": 200.0})
        ).data
        assert bad_cap["ok"] is False

    records = engine.audit.read_recent(limit=20)
    assert len(records) == 9
    outcomes_by_tool = [(r.tool, r.outcome) for r in records]
    assert outcomes_by_tool == [
        ("set_pdu_outlet_state", "success"),
        ("set_pdu_outlet_state", "success"),
        ("set_server_power_state", "success"),
        ("set_server_power_state", "success"),
        ("set_power_cap", "success"),
        ("set_power_cap", "denied"),
        ("set_pdu_outlet_state", "denied"),
        ("set_server_power_state", "denied"),
        ("set_power_cap", "denied"),
    ]


async def test_live_mode_blocks_inject_fault_and_audits(tmp_path: Path) -> None:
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
                capabilities=["measure_power", "host_rapl"],
                subcomponents=[
                    SubComponent(
                        component_id="pkg0",
                        component_type="rapl_domain",
                        name="package-0",
                    )
                ],
            )
        ],
        audit_log_path=tmp_path / "live-audit.jsonl",
    )
    engine = TelemetryEngine(config=cfg, mock=False, drivers={"linux_host": _StubLiveDriver()})
    mcp = create_mcp_server(engine)

    try:
        async with Client(mcp) as client:
            res = (await client.call_tool("inject_fault", {"scenario": "mains_failure"})).data
            assert res["ok"] is False
            assert "--mock" in res["error"]

        records = engine.audit.read_recent(10)
        assert len(records) == 1
        assert records[0].mode == "live"
        assert records[0].tool == "inject_fault"
        assert records[0].outcome == "denied"
    finally:
        await engine.close()


async def test_live_engine_honors_carbon_config_zone_override(tmp_path: Path) -> None:
    cfg = PowerbenchConfig(
        site=Site(site_id="s1", name="DC", region_zone="US-CAL-CISO"),
        racks=[Rack(rack_id="r1", site_id="s1", name="R1")],
        devices=[
            Device(
                device_id="host-1",
                site_id="s1",
                rack_id="r1",
                name="Host 1",
                device_type="linux_host",
                driver="linux_host",
                capabilities=["measure_power", "host_rapl"],
                metadata={},  # omits electricity_maps_zone
            )
        ],
        carbon=CarbonConfig(zone="DE", electricity_maps_api_key="em-test-key"),
        audit_log_path=tmp_path / "carbon-zone-audit.jsonl",
    )
    engine = TelemetryEngine(config=cfg, mock=False, drivers={"linux_host": _StubLiveDriver()})
    try:
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(ELECTRICITY_MAPS_LATEST_URL).mock(
                return_value=httpx.Response(200, json={"zone": "DE", "carbonIntensity": 410.0})
            )
            reading = await engine.get_power_telemetry("host-1")
            assert route.calls.last.request.url.params["zone"] == "DE"
            assert reading.carbon_intensity_gco2_kwh == pytest.approx(410.0)
            assert reading.estimated_co2e_kg_hr == pytest.approx(0.15 * 0.41)
    finally:
        await engine.close()
