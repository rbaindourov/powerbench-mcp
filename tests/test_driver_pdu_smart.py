"""Unit and protocol tests for SmartPduDriver (Raritan PDU2 + ServerTech Sentry3)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import httpx
import pytest
import respx

from powerbench_mcp.drivers.base import DriverAuthError, DriverError
from powerbench_mcp.drivers.pdu_smart import (
    OID_RARITAN_INLET_SENSOR_AVAIL,
    OID_RARITAN_INLET_SENSOR_DECIMALS,
    OID_RARITAN_INLET_SENSOR_VALUE,
    OID_RARITAN_OUTLET_SWITCH_OP,
    OID_RARITAN_OUTLET_SWITCH_STATE,
    OID_RARITAN_POLE_SENSOR_AVAIL,
    OID_RARITAN_POLE_SENSOR_DECIMALS,
    OID_RARITAN_POLE_SENSOR_VALUE,
    OID_SENTRY3_HUMID_VALUE,
    OID_SENTRY3_INFEED_TABLE,
    OID_SENTRY3_OUTLET_CONTROL,
    OID_SENTRY3_OUTLET_STATUS,
    OID_SENTRY3_SYSTEM_TOTAL_POWER,
    OID_SENTRY3_TEMP_VALUE,
    SmartPduDriver,
)
from powerbench_mcp.drivers.snmp_client import SnmpConfig
from powerbench_mcp.models import DataQuality, Device, OutletControlAction


class FakeSnmpClient:
    """In-memory SnmpClient fake recording SETs for PDU tests."""

    def __init__(self, oid_map: dict[str, int | str] | None = None) -> None:
        self.oid_map: dict[str, int | str] = dict(oid_map or {})
        self.sets: list[tuple[str, int | str]] = []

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
        self.sets.append((oid, value))
        self.oid_map[oid] = value


def _raritan_device(*, with_snmp: bool = True) -> Device:
    meta: dict[str, Any] = {
        "vendor": "raritan",
        "rest_url": "https://pdu-raritan.lab.local",
        "username": "admin",
        "password": "secret",
        "pdu_id": 1,
        "inlet_id": 1,
    }
    if with_snmp:
        meta.update(
            {
                "snmp_version": "2c",
                "snmp_community": "public",
                "snmp_write_community": "private",
            }
        )
    return Device(
        device_id="pdu-raritan-01",
        site_id="site-dc1",
        rack_id="rack-a1",
        name="Raritan PX3",
        device_type="pdu",
        driver="pdu_smart",
        vendor="raritan",
        host="pdu-raritan.lab.local",
        power_role="distribution",
        capabilities=["measure_power", "three_phase", "outlet_control", "thermal"],
        metadata=meta,
    )


def _servertech_device() -> Device:
    return Device(
        device_id="pdu-sentry-01",
        site_id="site-dc1",
        rack_id="rack-b1",
        name="ServerTech Sentry3",
        device_type="pdu",
        driver="pdu_smart",
        vendor="servertech",
        host="pdu-sentry.lab.local",
        power_role="distribution",
        capabilities=["measure_power", "three_phase", "outlet_control", "thermal"],
        metadata={
            "vendor": "servertech",
            "tower_id": 1,
            "infeed_id": 1,
            "snmp_version": "2c",
            "snmp_community": "public",
            "snmp_write_community": "private",
        },
    )


def _raritan_snmp_oids() -> dict[str, int | str]:
    # pduId=1, inletId=1
    return {
        f"{OID_RARITAN_INLET_SENSOR_AVAIL}.1.1.5": 1,
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.5": 4180,  # activePower 4180 W
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.6": 4310,  # apparentPower 4310 VA
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.1": 2010,  # rmsCurrent 20.10 A (default dec=2)
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.4": 2080,  # rmsVoltage 208.0 V (default dec=1)
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.7": 97,  # powerFactor 0.97 (default dec=2)
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.23": 600,  # frequency 60.0 Hz (default dec=1)
        f"{OID_RARITAN_INLET_SENSOR_VALUE}.1.1.8": 125000,  # activeEnergy 125 kWh
        f"{OID_RARITAN_INLET_SENSOR_DECIMALS}.1.1.8": 0,
        # Pole 1 (L1): explicit decimals=3 for current -> 6800 * 1e-3 = 6.8 A
        f"{OID_RARITAN_POLE_SENSOR_DECIMALS}.1.1.1.1": 3,
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.1.1": 6800,
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.1.4": 2081,  # 208.1 V
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.1.5": 1410,  # 1410 W
        # Pole 2 (L2): uses default decimals (2 for current -> 670 -> 6.7 A)
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.2.1": 670,
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.2.4": 2080,
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.2.5": 1390,
        # Pole 3 (L3)
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.3.1": 660,
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.3.4": 2079,
        f"{OID_RARITAN_POLE_SENSOR_VALUE}.1.1.3.5": 1380,
        # Outlets: 7=on, 8=off
        f"{OID_RARITAN_OUTLET_SWITCH_STATE}.1.1": 7,
        f"{OID_RARITAN_OUTLET_SWITCH_STATE}.1.2": 8,
    }


async def test_raritan_jsonrpc_primary_telemetry_and_outlet_control() -> None:
    dev = _raritan_device()
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://pdu-raritan.lab.local/model/pdu/0").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "_ret_": {
                            "temperature": {"value": 26.1},
                            "humidity": {"value": 43.0},
                            "outlets": [
                                {"name": "Server 1", "powerState": "on", "activePower": 350.0},
                                {"name": "Server 2", "powerState": "off", "activePower": 0.0},
                            ],
                        }
                    },
                },
            )
        )
        mock.post("https://pdu-raritan.lab.local/model/inlet/0").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "_ret_": {
                            "activePower": {"value": 4180.0},
                            "apparentPower": {"value": 4310.0},
                            "rmsCurrent": {"value": 20.1},
                            "rmsVoltage": {"value": 208.0},
                            "powerFactor": {"value": 0.97},
                            "lineFrequency": {"value": 60.0},
                            "activeEnergy": {"value": 85400.0},
                            "poles": [
                                {"activePower": 1410.0, "rmsCurrent": 6.8, "rmsVoltage": 208.0},
                                {"activePower": 1390.0, "rmsCurrent": 6.7, "rmsVoltage": 208.0},
                                {"activePower": 1380.0, "rmsCurrent": 6.6, "rmsVoltage": 208.0},
                            ],
                        }
                    },
                },
            )
        )
        # 1-based outlet "3" -> 0-based /model/outlet/2
        outlet_route = mock.post("https://pdu-raritan.lab.local/model/outlet/2").mock(
            return_value=httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        )

        driver = SmartPduDriver()
        try:
            reading = await driver.read_telemetry(dev)
            assert reading.quality_score == int(DataQuality.LIVE_DIRECT)
            assert reading.protocol_used == "raritan_jsonrpc"
            assert reading.fallback_active is False
            assert reading.watts == pytest.approx(4180.0)
            assert reading.va == pytest.approx(4310.0)
            assert reading.kwh == pytest.approx(85.4)
            assert reading.temp_c == pytest.approx(26.1)
            assert reading.humidity_pct == pytest.approx(43.0)
            assert set(reading.phases.keys()) == {"L1", "L2", "L3"}
            assert reading.phases["L1"].amps == pytest.approx(6.8)
            assert all(sc.component_type != "phase" for sc in reading.subcomponents)
            outlets = [sc for sc in reading.subcomponents if sc.component_type == "outlet"]
            assert [(o.outlet_number, o.state) for o in outlets] == [(1, "on"), (2, "off")]

            res = await driver.set_outlet_state(dev, "3", "cycle")
            assert res.ok is True
            assert res.target == "3"
            assert res.new_state == "on"
            sent_payload = json.loads(outlet_route.calls.last.request.content)
            assert sent_payload["method"] == "setPowerState"
            assert sent_payload["params"] == {"pstate": 2}
        finally:
            await driver.close()

    with pytest.raises(ValueError, match="1-based"):
        await SmartPduDriver().set_outlet_state(dev, "0", "off")


@pytest.mark.parametrize(
    "failure_side_effect",
    [
        httpx.TimeoutException("connect timeout"),
        httpx.ConnectError("connection refused"),
        httpx.Response(500, text="internal server error"),
    ],
)
async def test_raritan_automatic_snmp_fallback_on_rest_failure(
    failure_side_effect: Exception | httpx.Response,
) -> None:
    dev = _raritan_device(with_snmp=True)
    fake_snmp = FakeSnmpClient(_raritan_snmp_oids())

    with respx.mock() as mock:
        if isinstance(failure_side_effect, httpx.Response):
            mock.post("https://pdu-raritan.lab.local/model/pdu/0").mock(
                return_value=failure_side_effect
            )
            mock.post("https://pdu-raritan.lab.local/model/outlet/1").mock(
                return_value=failure_side_effect
            )
        else:
            mock.post("https://pdu-raritan.lab.local/model/pdu/0").mock(
                side_effect=failure_side_effect
            )
            mock.post("https://pdu-raritan.lab.local/model/outlet/1").mock(
                side_effect=failure_side_effect
            )

        driver = SmartPduDriver(snmp_client=fake_snmp)
        try:
            reading = await driver.read_telemetry(dev)
            assert reading.quality_score == int(DataQuality.FALLBACK_PROTOCOL)
            assert reading.fallback_active is True
            assert reading.protocol_used == "snmp_v2c_fallback"
            assert "Primary JSON-RPC failed; fell back to PDU2-MIB SNMP" in reading.notes
            assert reading.watts == pytest.approx(4180.0)
            assert reading.kwh == pytest.approx(125.0)
            assert reading.phases["L1"].amps == pytest.approx(6.8)
            assert reading.phases["L2"].amps == pytest.approx(6.7)
            assert reading.phases["L3"].amps == pytest.approx(6.6)
            outlets = {
                sc.outlet_number: sc.state
                for sc in reading.subcomponents
                if sc.component_type == "outlet"
            }
            assert outlets == {1: "on", 2: "off"}

            # Fallback outlet control: outlet "2" currently 8 (off) -> set "on" (1)
            res = await driver.set_outlet_state(dev, "2", "on")
            assert res.ok is True
            assert res.previous_state == "off"
            assert res.new_state == "on"
            assert fake_snmp.sets[-1] == (f"{OID_RARITAN_OUTLET_SWITCH_OP}.1.2", 1)
        finally:
            await driver.close()


@pytest.mark.parametrize(
    ("action", "expected_op", "expected_new_state"),
    [("off", 0, "off"), ("on", 1, "on"), ("cycle", 2, "on")],
)
async def test_raritan_snmp_switching_operations_mapping(
    action: OutletControlAction,
    expected_op: int,
    expected_new_state: str,
) -> None:
    dev = _raritan_device(with_snmp=True)
    dev.metadata.pop("rest_url")
    fake_snmp = FakeSnmpClient({f"{OID_RARITAN_OUTLET_SWITCH_STATE}.1.4": 7})
    driver = SmartPduDriver(snmp_client=fake_snmp)

    res = await driver.set_outlet_state(dev, "4", action)
    assert res.previous_state == "on"
    assert res.new_state == expected_new_state
    assert fake_snmp.sets == [(f"{OID_RARITAN_OUTLET_SWITCH_OP}.1.4", expected_op)]


async def test_raritan_auth_error_does_not_fallback() -> None:
    dev = _raritan_device(with_snmp=True)
    with respx.mock() as mock:
        mock.post("https://pdu-raritan.lab.local/model/pdu/0").mock(
            return_value=httpx.Response(401, text="Unauthorized")
        )
        driver = SmartPduDriver(snmp_client=FakeSnmpClient(_raritan_snmp_oids()))
        try:
            with pytest.raises(DriverAuthError):
                await driver.read_telemetry(dev)
        finally:
            await driver.close()


async def test_servertech_sentry3_three_phase_alarms_and_outlet_control() -> None:
    dev = _servertech_device()
    # Infeed 1 (L1) overloaded at 28.40 A (>24A), Infeed 2 (L2) 4.20 A, Infeed 3 (L3) 3.90 A
    oid_map: dict[str, int | str] = {
        OID_SENTRY3_SYSTEM_TOTAL_POWER: 7592,
        # L1 (.1.1)
        f"{OID_SENTRY3_INFEED_TABLE}.7.1.1": 2840,
        f"{OID_SENTRY3_INFEED_TABLE}.11.1.1": 2080,
        f"{OID_SENTRY3_INFEED_TABLE}.12.1.1": 5907,
        f"{OID_SENTRY3_INFEED_TABLE}.13.1.1": 6020,
        f"{OID_SENTRY3_INFEED_TABLE}.14.1.1": 98,
        f"{OID_SENTRY3_INFEED_TABLE}.15.1.1": 1245,  # 124.5 kWh
        # L2 (.1.2)
        f"{OID_SENTRY3_INFEED_TABLE}.7.1.2": 420,
        f"{OID_SENTRY3_INFEED_TABLE}.11.1.2": 2080,
        f"{OID_SENTRY3_INFEED_TABLE}.12.1.2": 874,
        f"{OID_SENTRY3_INFEED_TABLE}.13.1.2": 900,
        f"{OID_SENTRY3_INFEED_TABLE}.14.1.2": 97,
        f"{OID_SENTRY3_INFEED_TABLE}.15.1.2": 300,
        # L3 (.1.3)
        f"{OID_SENTRY3_INFEED_TABLE}.7.1.3": 390,
        f"{OID_SENTRY3_INFEED_TABLE}.11.1.3": 2080,
        f"{OID_SENTRY3_INFEED_TABLE}.12.1.3": 811,
        f"{OID_SENTRY3_INFEED_TABLE}.13.1.3": 840,
        f"{OID_SENTRY3_INFEED_TABLE}.14.1.3": 97,
        f"{OID_SENTRY3_INFEED_TABLE}.15.1.3": 255,
        # Environmental
        f"{OID_SENTRY3_TEMP_VALUE}.1.1": 265,  # 26.5 C
        f"{OID_SENTRY3_HUMID_VALUE}.1.1": 44,
        # Outlets: 1=on(1), 2=off(0)
        f"{OID_SENTRY3_OUTLET_STATUS}.1.1.1": 1,
        f"{OID_SENTRY3_OUTLET_STATUS}.1.1.2": 0,
    }
    fake_snmp = FakeSnmpClient(oid_map)
    driver = SmartPduDriver(snmp_client=fake_snmp)

    reading = await driver.read_telemetry(dev)
    assert reading.quality_score == int(DataQuality.LIVE_DIRECT)
    assert reading.protocol_used == "snmp_v2c"
    assert reading.watts == pytest.approx(7592.0)
    assert reading.kwh == pytest.approx(180.0)
    assert reading.temp_c == pytest.approx(26.5)
    assert reading.humidity_pct == pytest.approx(44.0)
    assert reading.phases["L1"].amps == pytest.approx(28.4)
    assert reading.phases["L2"].amps == pytest.approx(4.2)
    assert reading.phases["L3"].amps == pytest.approx(3.9)

    alarm_codes = {a.code for a in reading.alarms}
    assert alarm_codes == {"PHASE_OVERLOAD_L1", "PHASE_IMBALANCE"}

    report = await driver.diagnose(dev)
    assert report.healthy is False
    assert any("redistribute" in r.lower() for r in report.recommendations)
    assert any("imbalance" in r.lower() for r in report.recommendations)

    # Sentry3 outletControlAction: 1=on, 2=off, 3=cycle
    res_off = await driver.set_outlet_state(dev, "1", "off")
    assert res_off.previous_state == "on"
    assert res_off.new_state == "off"
    res_on = await driver.set_outlet_state(dev, "2", "on")
    assert res_on.previous_state == "off"
    assert res_on.new_state == "on"
    res_cycle = await driver.set_outlet_state(dev, "1", "cycle")
    assert res_cycle.new_state == "on"
    assert fake_snmp.sets == [
        (f"{OID_SENTRY3_OUTLET_CONTROL}.1.1.1", 2),
        (f"{OID_SENTRY3_OUTLET_CONTROL}.1.1.2", 1),
        (f"{OID_SENTRY3_OUTLET_CONTROL}.1.1.1", 3),
    ]


async def test_raritan_snmp_truth_value_false_skips_unavailable_sensors() -> None:
    dev = _raritan_device(with_snmp=True)
    dev.metadata.pop("rest_url")

    oid_map = _raritan_snmp_oids()
    # SNMP TruthValue 2 = false -> skip inlet activePower (sensor 5) and pole 2 current (sensor 1)
    oid_map[f"{OID_RARITAN_INLET_SENSOR_AVAIL}.1.1.5"] = 2
    oid_map[f"{OID_RARITAN_POLE_SENSOR_AVAIL}.1.1.1.1"] = 1
    oid_map[f"{OID_RARITAN_POLE_SENSOR_AVAIL}.1.1.2.1"] = 2

    driver = SmartPduDriver(snmp_client=FakeSnmpClient(oid_map))
    reading = await driver.read_telemetry(dev)

    # Inlet activePower was skipped, so total watts falls back to sum of pole watts (1410+1390+1380)
    assert reading.watts == pytest.approx(4180.0)
    # Pole 1 (L1) had TruthValue 1 (kept); Pole 2 (L2) current had TruthValue 2 (skipped)
    assert reading.phases["L1"].amps == pytest.approx(6.8)
    assert reading.phases["L2"].amps is None


async def test_raritan_malformed_json_raises_driver_error() -> None:
    dev = _raritan_device(with_snmp=True)
    with respx.mock() as mock:
        mock.post("https://pdu-raritan.lab.local/model/pdu/0").mock(
            return_value=httpx.Response(200, text="<html>not json</html>")
        )
        driver = SmartPduDriver()
        try:
            with pytest.raises(DriverError, match="Malformed JSON"):
                await driver.read_telemetry(dev)
        finally:
            await driver.close()


async def test_raritan_mixed_verify_tls_clients_created_and_closed() -> None:
    dev_insecure = _raritan_device(with_snmp=False)
    dev_insecure.metadata["verify_tls"] = False
    dev_insecure.metadata["rest_url"] = "https://pdu-insecure.lab.local"

    dev_secure = _raritan_device(with_snmp=False)
    dev_secure.device_id = "pdu-raritan-02"
    dev_secure.metadata["verify_tls"] = True
    dev_secure.metadata["rest_url"] = "https://pdu-secure.lab.local"

    driver = SmartPduDriver()
    client_false = driver._get_http_client(dev_insecure)
    client_true = driver._get_http_client(dev_secure)

    assert client_false is not client_true
    assert set(driver._owned_clients.keys()) == {False, True}

    await driver.close()
    assert client_false.is_closed is True
    assert client_true.is_closed is True
    assert driver._owned_clients == {}
