"""Unit and protocol tests for UpsSnmpDriver (RFC 1628, APC PowerNet, Eaton XUPS)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from powerbench_mcp.drivers.base import (
    DriverConnectionError,
    DriverTimeoutError,
    DriverUnsupportedError,
)
from powerbench_mcp.drivers.snmp_client import SnmpConfig
from powerbench_mcp.drivers.ups_snmp import (
    OID_APC_BAT_CAPACITY,
    OID_APC_BAT_RUNTIME_REMAINING,
    OID_APC_BAT_TEMPERATURE,
    OID_APC_INPUT_LINE_VOLTAGE,
    OID_APC_OUTPUT_ACTIVE_POWER,
    OID_APC_OUTPUT_LOAD,
    OID_APC_OUTPUT_VOLTAGE,
    OID_EATON_BAT_CAPACITY,
    OID_EATON_BAT_TIME_REMAINING,
    OID_EATON_ENV_AMBIENT_TEMP,
    OID_EATON_OUTPUT_LOAD,
    OID_EATON_OUTPUT_WATTS_1,
    OID_UPS_BATTERY_STATUS,
    OID_UPS_BATTERY_TEMPERATURE,
    OID_UPS_BATTERY_VOLTAGE,
    OID_UPS_EST_CHARGE_REMAINING,
    OID_UPS_EST_MINUTES_REMAINING,
    OID_UPS_INPUT_CURRENT_1,
    OID_UPS_INPUT_FREQUENCY_1,
    OID_UPS_INPUT_VOLTAGE_1,
    OID_UPS_OUTPUT_CURRENT_1,
    OID_UPS_OUTPUT_FREQUENCY,
    OID_UPS_OUTPUT_PERCENT_LOAD_1,
    OID_UPS_OUTPUT_POWER_1,
    OID_UPS_OUTPUT_SOURCE,
    OID_UPS_OUTPUT_VOLTAGE_1,
    OID_UPS_SECONDS_ON_BATTERY,
    UpsSnmpDriver,
)
from powerbench_mcp.models import DataQuality, Device


class FakeSnmpClient:
    """In-memory SnmpClient test double."""

    def __init__(
        self,
        oid_map: dict[str, int | str | None] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.oid_map: dict[str, int | str | None] = dict(oid_map or {})
        self.error = error
        self.requested_batches: list[list[str]] = []

    async def get(self, host: str, oid: str, config: SnmpConfig) -> int | str | None:
        if self.error is not None:
            raise self.error
        return self.oid_map.get(oid)

    async def get_many(
        self,
        host: str,
        oids: Sequence[str],
        config: SnmpConfig,
    ) -> dict[str, int | str | None]:
        if self.error is not None:
            raise self.error
        self.requested_batches.append(list(oids))
        return {oid: self.oid_map.get(oid) for oid in oids}

    async def walk(self, host: str, base_oid: str, config: SnmpConfig) -> dict[str, int | str]:
        if self.error is not None:
            raise self.error
        return {k: v for k, v in self.oid_map.items() if k.startswith(base_oid) and v is not None}

    async def set(self, host: str, oid: str, value: int | str, config: SnmpConfig) -> None:
        if self.error is not None:
            raise self.error
        self.oid_map[oid] = value


def _make_ups_device(vendor: str = "generic", host: str = "ups-a1.lab.local") -> Device:
    return Device(
        device_id="ups-01",
        site_id="site-dc1",
        rack_id="rack-a1",
        name="Test UPS",
        device_type="ups",
        driver="ups_snmp",
        vendor=vendor,
        host=host,
        power_role="ups",
        capabilities=["measure_power", "battery_telemetry", "thermal"],
        metadata={"vendor": vendor, "snmp_version": "2c", "snmp_community": "public"},
    )


async def test_rfc1628_ups_mib_parsing() -> None:
    fake = FakeSnmpClient(
        {
            OID_UPS_BATTERY_STATUS: 2,
            OID_UPS_SECONDS_ON_BATTERY: 0,
            OID_UPS_EST_MINUTES_REMAINING: 47,
            OID_UPS_EST_CHARGE_REMAINING: 100,
            OID_UPS_BATTERY_VOLTAGE: 540,  # 54.0 VDC
            OID_UPS_BATTERY_TEMPERATURE: 25,
            OID_UPS_INPUT_FREQUENCY_1: 600,  # 60.0 Hz
            OID_UPS_INPUT_VOLTAGE_1: 208,
            OID_UPS_INPUT_CURRENT_1: 215,  # 21.5 A
            OID_UPS_OUTPUT_SOURCE: 3,  # normal
            OID_UPS_OUTPUT_FREQUENCY: 600,  # 60.0 Hz
            OID_UPS_OUTPUT_VOLTAGE_1: 208,
            OID_UPS_OUTPUT_CURRENT_1: 212,  # 21.2 A
            OID_UPS_OUTPUT_POWER_1: 4200,
            OID_UPS_OUTPUT_PERCENT_LOAD_1: 42,
        }
    )
    driver = UpsSnmpDriver(snmp_client=fake)
    reading = await driver.read_telemetry(_make_ups_device("generic"))

    assert reading.quality_score == int(DataQuality.LIVE_DIRECT)
    assert reading.protocol_used == "snmp_v2c"
    assert reading.watts == pytest.approx(4200.0)
    assert reading.volts == pytest.approx(208.0)
    assert reading.amps == pytest.approx(21.2)
    assert reading.va == pytest.approx(208.0 * 21.2)
    assert reading.power_factor == pytest.approx(4200.0 / (208.0 * 21.2))
    assert reading.frequency_hz == pytest.approx(60.0)
    assert reading.battery_charge_pct == pytest.approx(100.0)
    assert reading.battery_runtime_sec == 47 * 60
    assert reading.ups_output_source == "normal"
    assert reading.temp_c == pytest.approx(25.0)
    assert reading.alarms == []
    assert len(reading.subcomponents) == 1
    bat = reading.subcomponents[0]
    assert bat.component_type == "battery"
    assert bat.state == "normal"
    assert bat.volts == pytest.approx(54.0)
    assert "output_load_pct=42.0%" in reading.notes


async def test_apc_powernet_extensions_and_timeticks_scaling() -> None:
    # RFC 1628 scalars absent; APC PowerNet OIDs provide TimeTicks (1/100s) & power.
    fake = FakeSnmpClient(
        {
            OID_UPS_OUTPUT_SOURCE: 3,
            OID_APC_BAT_CAPACITY: 92,
            OID_APC_BAT_TEMPERATURE: 26,
            OID_APC_BAT_RUNTIME_REMAINING: 282000,  # 282000 centiseconds = 2820 s
            OID_APC_INPUT_LINE_VOLTAGE: 207,
            OID_APC_OUTPUT_VOLTAGE: 208,
            OID_APC_OUTPUT_LOAD: 38,
            OID_APC_OUTPUT_ACTIVE_POWER: 3800,
        }
    )
    driver = UpsSnmpDriver(snmp_client=fake)
    reading = await driver.read_telemetry(_make_ups_device("apc"))

    assert reading.watts == pytest.approx(3800.0)
    assert reading.volts == pytest.approx(208.0)
    assert reading.battery_charge_pct == pytest.approx(92.0)
    assert reading.battery_runtime_sec == 2820
    assert reading.temp_c == pytest.approx(26.0)
    assert "output_load_pct=38.0%" in reading.notes


async def test_eaton_xups_extensions() -> None:
    fake = FakeSnmpClient(
        {
            OID_UPS_OUTPUT_SOURCE: 3,
            OID_EATON_BAT_TIME_REMAINING: 1950,
            OID_EATON_BAT_CAPACITY: 88,
            OID_EATON_OUTPUT_LOAD: 45,
            OID_EATON_OUTPUT_WATTS_1: 3150,
            OID_EATON_ENV_AMBIENT_TEMP: 24,
        }
    )
    driver = UpsSnmpDriver(snmp_client=fake)
    reading = await driver.read_telemetry(_make_ups_device("eaton"))

    assert reading.watts == pytest.approx(3150.0)
    assert reading.battery_charge_pct == pytest.approx(88.0)
    assert reading.battery_runtime_sec == 1950
    assert reading.temp_c == pytest.approx(24.0)
    assert "output_load_pct=45.0%" in reading.notes


async def test_ups_on_battery_and_battery_low_alarms_and_diagnose() -> None:
    fake = FakeSnmpClient(
        {
            OID_UPS_BATTERY_STATUS: 3,  # low
            OID_UPS_SECONDS_ON_BATTERY: 120,
            OID_UPS_EST_MINUTES_REMAINING: 8,
            OID_UPS_EST_CHARGE_REMAINING: 18,
            OID_UPS_BATTERY_TEMPERATURE: 39,  # >= 38C thermal critical
            OID_UPS_OUTPUT_SOURCE: 5,  # battery
            OID_UPS_OUTPUT_VOLTAGE_1: 208,
            OID_UPS_OUTPUT_POWER_1: 3900,
        }
    )
    driver = UpsSnmpDriver(snmp_client=fake)
    dev = _make_ups_device("apc")
    reading = await driver.read_telemetry(dev)

    alarm_codes = {a.code for a in reading.alarms}
    assert alarm_codes == {"UPS_ON_BATTERY", "BATTERY_LOW"}

    report = await driver.diagnose(dev)
    assert report.healthy is False
    assert report.connectivity_ok is True
    assert report.battery_health == "low"
    breach_codes = {a.code for a in report.threshold_breaches}
    assert {"UPS_ON_BATTERY", "BATTERY_LOW", "THERMAL_CRITICAL"} <= breach_codes
    assert any("battery" in rec.lower() for rec in report.recommendations)
    assert any("<15 min" in rec for rec in report.recommendations)


async def test_ups_diagnose_battery_health_depleted_and_normal() -> None:
    depleted_fake = FakeSnmpClient(
        {
            OID_UPS_BATTERY_STATUS: 4,
            OID_UPS_EST_CHARGE_REMAINING: 0,
            OID_UPS_OUTPUT_SOURCE: 3,
        }
    )
    depleted_report = await UpsSnmpDriver(depleted_fake).diagnose(_make_ups_device())
    assert depleted_report.battery_health == "depleted"
    assert depleted_report.healthy is False

    normal_fake = FakeSnmpClient(
        {
            OID_UPS_BATTERY_STATUS: 2,
            OID_UPS_EST_CHARGE_REMAINING: 98,
            OID_UPS_EST_MINUTES_REMAINING: 45,
            OID_UPS_BATTERY_TEMPERATURE: 24,
            OID_UPS_OUTPUT_SOURCE: 3,
            OID_UPS_OUTPUT_POWER_1: 2100,
        }
    )
    normal_report = await UpsSnmpDriver(normal_fake).diagnose(_make_ups_device())
    assert normal_report.battery_health == "normal"
    assert normal_report.healthy is True
    assert normal_report.threshold_breaches == []


async def test_ups_missing_oids_and_transport_errors() -> None:
    empty_driver = UpsSnmpDriver(snmp_client=FakeSnmpClient({}))
    dev = _make_ups_device()
    empty_reading = await empty_driver.read_telemetry(dev)
    assert empty_reading.quality_score == int(DataQuality.UNAVAILABLE)
    assert empty_reading.watts is None
    assert "No UPS SNMP OIDs returned values" in empty_reading.notes

    empty_report = await empty_driver.diagnose(dev)
    assert empty_report.connectivity_ok is False
    assert empty_report.healthy is False
    assert empty_report.battery_health == "unknown"

    timeout_driver = UpsSnmpDriver(
        snmp_client=FakeSnmpClient(error=DriverTimeoutError("timed out"))
    )
    with pytest.raises(DriverTimeoutError):
        await timeout_driver.read_telemetry(dev)

    timeout_report = await timeout_driver.diagnose(dev)
    assert timeout_report.connectivity_ok is False
    assert timeout_report.healthy is False
    assert timeout_report.threshold_breaches[0].code == "DRIVER_UNREACHABLE"

    no_host_dev = _make_ups_device(host="")
    with pytest.raises(DriverConnectionError, match="no host"):
        await empty_driver.read_telemetry(no_host_dev)

    with pytest.raises(DriverUnsupportedError):
        await empty_driver.set_outlet_state(dev, "1", "off")
