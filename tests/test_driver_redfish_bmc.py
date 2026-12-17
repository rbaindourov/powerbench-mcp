"""Unit and protocol tests for RedfishBmcDriver."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from powerbench_mcp.drivers.base import DriverAuthError, DriverTimeoutError
from powerbench_mcp.drivers.redfish_bmc import RedfishBmcDriver
from powerbench_mcp.models import DataQuality, Device, ServerPowerAction


def _make_server_device(
    *,
    chassis_id: str | None = None,
    system_id: str | None = None,
    token: str | None = None,
) -> Device:
    meta: dict[str, Any] = {
        "rest_url": "https://bmc-gpu-01.lab.local",
        "username": "redfish-admin",
        "password": "secret",
    }
    if token is not None:
        meta["token"] = token
    if chassis_id is not None:
        meta["chassis_id"] = chassis_id
    if system_id is not None:
        meta["system_id"] = system_id
    return Device(
        device_id="srv-gpu-01",
        site_id="site-dc1",
        rack_id="rack-a1",
        name="8xGPU AI Node",
        device_type="server",
        driver="redfish_bmc",
        vendor="supermicro",
        host="bmc-gpu-01.lab.local",
        power_role="it_load",
        max_power_cap_watts=6000.0,
        capabilities=["measure_power", "redfish_power", "power_cap", "thermal"],
        metadata=meta,
    )


async def test_redfish_autodiscovery_power_thermal_inlet_preference() -> None:
    dev = _make_server_device()
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis").mock(
            return_value=httpx.Response(
                200,
                json={"Members": [{"@odata.id": "/redfish/v1/Chassis/1"}]},
            )
        )
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/1/Power").mock(
            return_value=httpx.Response(
                200,
                headers={"ETag": 'W/"power-etag-1"'},
                json={
                    "PowerControl": [
                        {
                            "MemberId": "0",
                            "PowerConsumedWatts": 2400.0,
                            "PowerMetrics": {
                                "AverageConsumedWatts": 2350.0,
                                "MaxConsumedWatts": 2800.0,
                            },
                            "PowerLimit": {"LimitInWatts": 4500},
                        }
                    ],
                    "Voltages": [
                        {"Name": "VCore", "ReadingVolts": 1.2},
                        {"Name": "AC Input Voltage", "ReadingVolts": 208.5},
                    ],
                    "PowerSupplies": [
                        {
                            "MemberId": "0",
                            "Name": "PSU1",
                            "LastPowerOutputWatts": 1220.0,
                            "LineInputVoltage": 208.5,
                            "Status": {"State": "Enabled", "Health": "OK"},
                        },
                        {
                            "MemberId": "1",
                            "Name": "PSU2",
                            "LastPowerOutputWatts": 1180.0,
                            "Status": {"State": "Enabled", "Health": "Warning"},
                        },
                    ],
                },
            )
        )
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/1/Thermal").mock(
            return_value=httpx.Response(
                200,
                json={
                    "Temperatures": [
                        {"MemberId": "0", "Name": "CPU1 Temp", "ReadingCelsius": 64.0},
                        {"MemberId": "1", "Name": "Inlet Temp", "ReadingCelsius": 27.5},
                        {"MemberId": "2", "Name": "Exhaust Temp", "ReadingCelsius": 41.0},
                    ],
                    "Fans": [
                        {
                            "MemberId": "0",
                            "Name": "Fan1",
                            "Reading": 7200,
                            "ReadingUnits": "RPM",
                            "Status": {"State": "Enabled", "Health": "OK"},
                        }
                    ],
                },
            )
        )

        driver = RedfishBmcDriver()
        try:
            reading = await driver.read_telemetry(dev)
            assert reading.quality_score == int(DataQuality.LIVE_DIRECT)
            assert reading.protocol_used == "redfish"
            assert reading.watts == pytest.approx(2400.0)
            assert reading.power_cap_watts == pytest.approx(4500.0)
            assert reading.volts == pytest.approx(208.5)
            # Prefers Inlet Temp (27.5 C) over higher CPU/Exhaust temps
            assert reading.temp_c == pytest.approx(27.5)
            assert 'redfish_etag=W/"power-etag-1"' in reading.notes

            psus = [sc for sc in reading.subcomponents if sc.component_type == "psu"]
            assert len(psus) == 2
            assert psus[0].watts == pytest.approx(1220.0)
            assert psus[1].watts == pytest.approx(1180.0)
            fans = [sc for sc in reading.subcomponents if sc.rpm is not None]
            assert len(fans) == 1
            assert fans[0].rpm == pytest.approx(7200.0)

            assert len(reading.alarms) == 1
            assert reading.alarms[0].code == "PSU_FAULT"
            assert reading.alarms[0].severity == "warning"
        finally:
            await driver.close()


@pytest.mark.parametrize(
    ("action", "expected_reset_type"),
    [
        ("on", "On"),
        ("graceful_shutdown", "GracefulShutdown"),
        ("force_restart", "ForceRestart"),
    ],
)
async def test_redfish_systems_discovery_and_reset_mapping(
    action: ServerPowerAction,
    expected_reset_type: str,
) -> None:
    dev = _make_server_device(token="x-secret-token")
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Systems").mock(
            return_value=httpx.Response(
                200,
                json={"Members": [{"@odata.id": "/redfish/v1/Systems/System.Embedded.1"}]},
            )
        )
        reset_route = mock.post(
            "https://bmc-gpu-01.lab.local/redfish/v1/Systems/System.Embedded.1/Actions/ComputerSystem.Reset"
        ).mock(return_value=httpx.Response(204))

        driver = RedfishBmcDriver()
        try:
            res = await driver.set_server_power_state(dev, action)
            assert res.ok is True
            assert res.target == "System.Embedded.1"
            assert res.new_state == expected_reset_type
            req = reset_route.calls.last.request
            assert req.headers.get("X-Auth-Token") == "x-secret-token"
            assert json.loads(req.content) == {"ResetType": expected_reset_type}
        finally:
            await driver.close()


async def test_redfish_set_power_cap_etag_if_match_and_validation() -> None:
    dev = _make_server_device(chassis_id="Self")
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/Self/Power").mock(
            return_value=httpx.Response(
                200,
                headers={"ETag": '"abc-123"'},
                json={"PowerControl": [{"MemberId": "0", "PowerLimit": {"LimitInWatts": 4500}}]},
            )
        )
        patch_route = mock.patch("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/Self/Power").mock(
            return_value=httpx.Response(200, json={})
        )

        driver = RedfishBmcDriver()
        try:
            res = await driver.set_power_cap(dev, 3600.4)
            assert res.ok is True
            assert res.previous_state == "4500"
            assert res.new_state == "3600"
            req = patch_route.calls.last.request
            assert req.headers.get("If-Match") == '"abc-123"'
            assert json.loads(req.content) == {
                "PowerControl": [{"MemberId": "0", "PowerLimit": {"LimitInWatts": 3600}}]
            }

            with pytest.raises(ValueError, match="> 0"):
                await driver.set_power_cap(dev, 0.0)

            with pytest.raises(ValueError, match="max_power_cap_watts"):
                await driver.set_power_cap(dev, 6500.0)
        finally:
            await driver.close()


async def test_redfish_thermal_404_graceful_skip_and_error_mapping() -> None:
    dev = _make_server_device(chassis_id="1")
    with respx.mock() as mock:
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/1/Power").mock(
            return_value=httpx.Response(
                200,
                json={
                    "PowerControl": [
                        {"MemberId": "0", "PowerMetrics": {"AverageConsumedWatts": 900.0}}
                    ]
                },
            )
        )
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/1/Thermal").mock(
            return_value=httpx.Response(404)
        )

        driver = RedfishBmcDriver()
        try:
            reading = await driver.read_telemetry(dev)
            assert reading.watts == pytest.approx(900.0)
            assert reading.temp_c is None
            assert any("Thermal endpoint unavailable" in n for n in reading.notes)
        finally:
            await driver.close()

    with respx.mock() as mock:
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/1/Power").mock(
            return_value=httpx.Response(401)
        )
        driver = RedfishBmcDriver()
        try:
            with pytest.raises(DriverAuthError):
                await driver.read_telemetry(dev)
        finally:
            await driver.close()

    with respx.mock() as mock:
        mock.get("https://bmc-gpu-01.lab.local/redfish/v1/Chassis/1/Power").mock(
            side_effect=httpx.TimeoutException("timeout")
        )
        driver = RedfishBmcDriver()
        try:
            with pytest.raises(DriverTimeoutError):
                await driver.read_telemetry(dev)
        finally:
            await driver.close()
