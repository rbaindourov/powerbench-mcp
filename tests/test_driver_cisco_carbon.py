"""Unit and protocol tests for CiscoSwitchDriver and ElectricityMapsClient."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import httpx
import pytest
import respx

from powerbench_mcp.drivers.carbon import ELECTRICITY_MAPS_LATEST_URL, ElectricityMapsClient
from powerbench_mcp.drivers.cisco_switch import (
    OID_CEFC_FRU_POWER_OPER_STATUS,
    OID_CEFC_FRU_TOTAL_DRAWN_CURRENT,
    OID_CEFC_POWER_UNITS,
    OID_CISCO_ENVMON_TEMP_DESCR,
    OID_CISCO_ENVMON_TEMP_VALUE,
    OID_ENT_PHYSICAL_DESCR,
    OID_ENT_PHYSICAL_NAME,
    CiscoSwitchDriver,
)
from powerbench_mcp.drivers.snmp_client import SnmpConfig
from powerbench_mcp.models import DataQuality, Device


class FakeSnmpClient:
    """In-memory SnmpClient fake for Cisco SNMP MIB tests."""

    def __init__(self, oid_map: dict[str, int | str] | None = None) -> None:
        self.oid_map: dict[str, int | str] = dict(oid_map or {})

    async def get(self, host: str, oid: str, config: SnmpConfig) -> int | str | None:
        return self.oid_map.get(oid)

    async def get_many(
        self,
        host: str,
        oids: Sequence[str],
        config: SnmpConfig,
    ) -> dict[str, int | str | None]:
        return {oid: self.oid_map.get(oid) for oid in oids}

    async def walk(self, host: str, base_oid: str, config: SnmpConfig) -> dict[str, int | str]:
        prefix = f"{base_oid}."
        return {
            oid: val
            for oid, val in self.oid_map.items()
            if oid == base_oid or oid.startswith(prefix)
        }

    async def set(self, host: str, oid: str, value: int | str, config: SnmpConfig) -> None:
        self.oid_map[oid] = value


def _make_cisco_device(*, nxapi: bool = True) -> Device:
    meta: dict[str, Any] = {
        "nominal_voltage": 12.0,
        "electricity_maps_zone": "US-CAL-CISO",
        "snmp_version": "2c",
        "snmp_community": "public",
    }
    if nxapi:
        meta.update(
            {
                "nxapi_url": "https://nexus-a1.lab.local/ins",
                "username": "admin",
                "password": "secret",
            }
        )
    return Device(
        device_id="sw-nexus-01",
        site_id="site-dc1",
        rack_id="rack-a1",
        name="Cisco Nexus 93180YC-FX3",
        device_type="switch",
        driver="cisco_switch",
        vendor="cisco",
        host="nexus-a1.lab.local",
        power_role="network",
        capabilities=["measure_power", "thermal", "carbon_aware"],
        metadata=meta,
    )


def _nxapi_response(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "ins_api": {
                "version": "1.0",
                "outputs": {"output": {"code": "200", "msg": "Success", "body": body}},
            }
        },
    )


async def test_nxapi_dict_vs_list_unit_stripping_and_trapezoidal_kwh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = _make_cisco_device(nxapi=True)
    fake_clock = [1000.0]
    monkeypatch.setattr(
        "powerbench_mcp.drivers.cisco_switch.time.monotonic",
        lambda: fake_clock[0],
    )

    call_idx = 0

    def nxapi_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        payload = json.loads(request.content)
        cmd = payload["ins_api"]["input"]
        if cmd == "show environment power":
            call_idx += 1
            if call_idx == 1:
                # Single dict ROW_psinfo with unit suffixes
                return _nxapi_response(
                    {
                        "powersup": {
                            "TABLE_psinfo": {
                                "ROW_psinfo": {
                                    "psnum": "1",
                                    "psmodel": "NXA-PAC-650W-PE",
                                    "actual_out": "380.0 Watts",
                                    "actual_input": "400 W",
                                    "status": "Ok",
                                }
                            }
                        }
                    }
                )
            # Second poll: list[dict] ROW_psinfo with higher wattage (420 W total)
            return _nxapi_response(
                {
                    "powersup": {
                        "TABLE_psinfo": {
                            "ROW_psinfo": [
                                {
                                    "psnum": "1",
                                    "psmodel": "NXA-PAC-650W-PE",
                                    "actual_out": "220 W",
                                    "actual_input": "230 W",
                                    "status": "Ok",
                                },
                                {
                                    "psnum": "2",
                                    "psmodel": "NXA-PAC-650W-PE",
                                    "watts": "200 Watts",
                                    "actual_input": "210 W",
                                    "status": "Shutdown",
                                },
                            ]
                        }
                    }
                }
            )
        # show environment temperature: dict on 1st call, list[dict] on 2nd
        if call_idx == 1:
            return _nxapi_response(
                {
                    "TABLE_tempinfo": {
                        "ROW_tempinfo": {
                            "sensor": "Front-Inlet",
                            "curtemp": "28 C",
                            "alarmstatus": "Ok",
                        }
                    }
                }
            )
        return _nxapi_response(
            {
                "TABLE_tempinfo": {
                    "ROW_tempinfo": [
                        {"sensor": "Front-Inlet", "curtemp": "29.5 C"},
                        {"sensor": "ASIC-Die", "curtemp": "48 C"},
                    ]
                }
            }
        )

    carbon = ElectricityMapsClient(api_key=None, default_intensity=320.0)
    with respx.mock() as mock:
        mock.post("https://nexus-a1.lab.local/ins").mock(side_effect=nxapi_handler)
        driver = CiscoSwitchDriver(carbon_client=carbon)
        try:
            r1 = await driver.read_telemetry(dev)
            assert r1.quality_score == int(DataQuality.LIVE_DIRECT)
            assert r1.protocol_used == "nxapi_rest"
            assert r1.watts == pytest.approx(380.0)
            assert r1.power_factor == pytest.approx(380.0 / 400.0)
            assert r1.temp_c == pytest.approx(28.0)
            assert r1.kwh == pytest.approx(0.0)
            assert r1.carbon_intensity_gco2_kwh == pytest.approx(320.0)
            assert r1.estimated_co2e_kg_hr == pytest.approx((380.0 / 1000.0) * 320.0 / 1000.0)

            # Advance clock by 1800s (0.5 hr): avg=(380+420)/2=400W => +0.2 kWh
            fake_clock[0] += 1800.0
            r2 = await driver.read_telemetry(dev)
            assert r2.watts == pytest.approx(420.0)
            assert r2.kwh == pytest.approx(0.2)
            assert r2.temp_c == pytest.approx(29.5)  # Prefers Inlet sensor
            assert any(a.code == "PSU_FAULT" for a in r2.alarms)
        finally:
            await driver.close()


async def test_cisco_snmp_cefc_octet_string_parsing_and_nxapi_fallback() -> None:
    oid_map: dict[str, int | str] = {
        f"{OID_ENT_PHYSICAL_NAME}.10": "PowerSupply 1",
        f"{OID_ENT_PHYSICAL_DESCR}.20": "PowerSupply 2",
        f"{OID_CEFC_POWER_UNITS}.10": "CentiAmps @ 12V",
        f"{OID_CEFC_FRU_TOTAL_DRAWN_CURRENT}.10": 1500,  # 15.00 A * 12V = 180.0 W
        f"{OID_CEFC_FRU_POWER_OPER_STATUS}.10": 2,  # on
        f"{OID_CEFC_POWER_UNITS}.20": "MilliAmps @ 54V",
        f"{OID_CEFC_FRU_TOTAL_DRAWN_CURRENT}.20": 4000,  # 4.000 A * 54V = 216.0 W
        f"{OID_CEFC_FRU_POWER_OPER_STATUS}.20": 8,  # failed -> PSU_FAULT
        f"{OID_CISCO_ENVMON_TEMP_DESCR}.1": "Intake Sensor 1",
        f"{OID_CISCO_ENVMON_TEMP_VALUE}.1": 27,
        f"{OID_CISCO_ENVMON_TEMP_DESCR}.2": "Outlet Exhaust",
        f"{OID_CISCO_ENVMON_TEMP_VALUE}.2": 39,
    }
    fake_snmp = FakeSnmpClient(oid_map)
    carbon = ElectricityMapsClient(api_key=None, default_intensity=300.0)

    # Direct SNMP mode
    snmp_dev = _make_cisco_device(nxapi=False)
    snmp_driver = CiscoSwitchDriver(snmp_client=fake_snmp, carbon_client=carbon)
    reading = await snmp_driver.read_telemetry(snmp_dev)

    assert reading.quality_score == int(DataQuality.LIVE_DIRECT)
    assert reading.protocol_used == "snmp_v2c"
    assert reading.fallback_active is False
    assert reading.watts == pytest.approx(396.0)
    assert reading.amps == pytest.approx(19.0)
    assert reading.temp_c == pytest.approx(27.0)
    assert any(a.code == "PSU_FAULT" for a in reading.alarms)
    psus = {sc.component_id: sc for sc in reading.subcomponents if sc.component_type == "psu"}
    assert psus["fru-10"].name == "PowerSupply 1"
    assert psus["fru-10"].watts == pytest.approx(180.0)
    assert psus["fru-20"].name == "PowerSupply 2"
    assert psus["fru-20"].watts == pytest.approx(216.0)

    # NX-API timeout -> automatic Cisco SNMP fallback
    nxapi_dev = _make_cisco_device(nxapi=True)
    with respx.mock() as mock:
        mock.post("https://nexus-a1.lab.local/ins").mock(
            side_effect=httpx.TimeoutException("nxapi timeout")
        )
        fb_driver = CiscoSwitchDriver(snmp_client=fake_snmp, carbon_client=carbon)
        try:
            fb_reading = await fb_driver.read_telemetry(nxapi_dev)
            assert fb_reading.quality_score == int(DataQuality.FALLBACK_PROTOCOL)
            assert fb_reading.fallback_active is True
            assert fb_reading.protocol_used == "snmp_v2c_fallback"
            assert fb_reading.watts == pytest.approx(396.0)
            assert any("fell back to Cisco SNMP" in n for n in fb_reading.notes)
        finally:
            await fb_driver.close()


async def test_electricity_maps_ttl_cache_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clock = [100.0]
    monkeypatch.setattr(
        "powerbench_mcp.drivers.carbon.time.monotonic",
        lambda: fake_clock[0],
    )

    # 1. No API key -> immediate default fallback
    no_key_client = ElectricityMapsClient(api_key=None, default_intensity=320.0)
    val, note = await no_key_client.get_carbon_intensity("US-CAL-CISO")
    assert val == pytest.approx(320.0)
    assert "no Electricity Maps API key" in note

    # 2. Live query + TTL cache hit + expiry refresh
    with respx.mock() as mock:
        route = mock.get(ELECTRICITY_MAPS_LATEST_URL).mock(
            side_effect=[
                httpx.Response(200, json={"zone": "US-CAL-CISO", "carbonIntensity": 215.5}),
                httpx.Response(200, json={"zone": "US-CAL-CISO", "carbonIntensity": 240.0}),
            ]
        )
        client = ElectricityMapsClient(
            api_key="em-live-key",
            default_intensity=320.0,
            cache_ttl_sec=900,
        )
        try:
            v1, n1 = await client.get_carbon_intensity("US-CAL-CISO")
            assert v1 == pytest.approx(215.5)
            assert n1 == "electricity_maps:US-CAL-CISO"
            assert route.calls.last.request.headers["auth-token"] == "em-live-key"

            # Within TTL -> served from cache without second HTTP call
            fake_clock[0] += 300.0
            v2, n2 = await client.get_carbon_intensity("US-CAL-CISO")
            assert v2 == pytest.approx(215.5)
            assert n2 == "electricity_maps:US-CAL-CISO (cached)"
            assert route.call_count == 1

            # Past TTL -> refreshes from API
            fake_clock[0] += 700.0
            v3, n3 = await client.get_carbon_intensity("US-CAL-CISO")
            assert v3 == pytest.approx(240.0)
            assert n3 == "electricity_maps:US-CAL-CISO"
            assert route.call_count == 2
        finally:
            await client.close()

    # 3. HTTP 503 & network exception fallback
    with respx.mock() as mock:
        mock.get(ELECTRICITY_MAPS_LATEST_URL).mock(
            side_effect=[
                httpx.Response(503, text="Service Unavailable"),
                httpx.ConnectError("dns fail"),
                httpx.Response(200, json={"carbonIntensity": -10}),
            ]
        )
        err_client = ElectricityMapsClient(api_key="k", default_intensity=310.0, cache_ttl_sec=0)
        try:
            v_http, n_http = await err_client.get_carbon_intensity("US-TEX-ERCO")
            assert v_http == pytest.approx(310.0)
            assert "HTTP 503" in n_http

            v_net, n_net = await err_client.get_carbon_intensity("US-TEX-ERCO")
            assert v_net == pytest.approx(310.0)
            assert "ConnectError" in n_net

            v_neg, n_neg = await err_client.get_carbon_intensity("US-TEX-ERCO")
            assert v_neg == pytest.approx(310.0)
            assert "negative carbonIntensity" in n_neg
        finally:
            await err_client.close()
