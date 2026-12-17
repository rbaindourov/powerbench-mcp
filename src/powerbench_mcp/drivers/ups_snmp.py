"""Clean-room UPS SNMP driver supporting RFC 1628 UPS-MIB, APC PowerNet-MIB, and Eaton XUPS-MIB."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from powerbench_mcp.drivers.base import BaseDriver, DriverConnectionError, DriverError
from powerbench_mcp.drivers.snmp_client import PySnmpClient, SnmpClient, SnmpConfig
from powerbench_mcp.models import (
    DataQuality,
    Device,
    DeviceAlarm,
    DiagnosticReport,
    SubComponent,
    TelemetryReading,
)

# RFC 1628 UPS-MIB (.1.3.6.1.2.1.33.1.*)
OID_UPS_BATTERY_STATUS = ".1.3.6.1.2.1.33.1.2.1.0"
OID_UPS_SECONDS_ON_BATTERY = ".1.3.6.1.2.1.33.1.2.2.0"
OID_UPS_EST_MINUTES_REMAINING = ".1.3.6.1.2.1.33.1.2.3.0"
OID_UPS_EST_CHARGE_REMAINING = ".1.3.6.1.2.1.33.1.2.4.0"
OID_UPS_BATTERY_VOLTAGE = ".1.3.6.1.2.1.33.1.2.5.0"
OID_UPS_BATTERY_TEMPERATURE = ".1.3.6.1.2.1.33.1.2.7.0"
OID_UPS_INPUT_FREQUENCY_1 = ".1.3.6.1.2.1.33.1.3.3.1.2.1"
OID_UPS_INPUT_VOLTAGE_1 = ".1.3.6.1.2.1.33.1.3.3.1.3.1"
OID_UPS_INPUT_CURRENT_1 = ".1.3.6.1.2.1.33.1.3.3.1.4.1"
OID_UPS_OUTPUT_SOURCE = ".1.3.6.1.2.1.33.1.4.1.0"
OID_UPS_OUTPUT_FREQUENCY = ".1.3.6.1.2.1.33.1.4.2.0"
OID_UPS_OUTPUT_VOLTAGE_1 = ".1.3.6.1.2.1.33.1.4.4.1.2.1"
OID_UPS_OUTPUT_CURRENT_1 = ".1.3.6.1.2.1.33.1.4.4.1.3.1"
OID_UPS_OUTPUT_POWER_1 = ".1.3.6.1.2.1.33.1.4.4.1.4.1"
OID_UPS_OUTPUT_PERCENT_LOAD_1 = ".1.3.6.1.2.1.33.1.4.4.1.5.1"

RFC1628_OIDS: tuple[str, ...] = (
    OID_UPS_BATTERY_STATUS,
    OID_UPS_SECONDS_ON_BATTERY,
    OID_UPS_EST_MINUTES_REMAINING,
    OID_UPS_EST_CHARGE_REMAINING,
    OID_UPS_BATTERY_VOLTAGE,
    OID_UPS_BATTERY_TEMPERATURE,
    OID_UPS_INPUT_FREQUENCY_1,
    OID_UPS_INPUT_VOLTAGE_1,
    OID_UPS_INPUT_CURRENT_1,
    OID_UPS_OUTPUT_SOURCE,
    OID_UPS_OUTPUT_FREQUENCY,
    OID_UPS_OUTPUT_VOLTAGE_1,
    OID_UPS_OUTPUT_CURRENT_1,
    OID_UPS_OUTPUT_POWER_1,
    OID_UPS_OUTPUT_PERCENT_LOAD_1,
)

# APC PowerNet-MIB (.1.3.6.1.4.1.318.1.1.1.*)
OID_APC_BAT_CAPACITY = ".1.3.6.1.4.1.318.1.1.1.2.2.1.0"
OID_APC_BAT_TEMPERATURE = ".1.3.6.1.4.1.318.1.1.1.2.2.2.0"
OID_APC_BAT_RUNTIME_REMAINING = ".1.3.6.1.4.1.318.1.1.1.2.2.3.0"
OID_APC_INPUT_LINE_VOLTAGE = ".1.3.6.1.4.1.318.1.1.1.3.2.1.0"
OID_APC_OUTPUT_VOLTAGE = ".1.3.6.1.4.1.318.1.1.1.4.2.1.0"
OID_APC_OUTPUT_LOAD = ".1.3.6.1.4.1.318.1.1.1.4.2.3.0"
OID_APC_OUTPUT_ACTIVE_POWER = ".1.3.6.1.4.1.318.1.1.1.4.2.8.0"

APC_OIDS: tuple[str, ...] = (
    OID_APC_BAT_CAPACITY,
    OID_APC_BAT_TEMPERATURE,
    OID_APC_BAT_RUNTIME_REMAINING,
    OID_APC_INPUT_LINE_VOLTAGE,
    OID_APC_OUTPUT_VOLTAGE,
    OID_APC_OUTPUT_LOAD,
    OID_APC_OUTPUT_ACTIVE_POWER,
)

# Eaton XUPS-MIB (.1.3.6.1.4.1.534.1.*)
OID_EATON_BAT_TIME_REMAINING = ".1.3.6.1.4.1.534.1.2.1.0"
OID_EATON_BAT_CAPACITY = ".1.3.6.1.4.1.534.1.2.4.0"
OID_EATON_OUTPUT_LOAD = ".1.3.6.1.4.1.534.1.4.1.0"
OID_EATON_OUTPUT_WATTS_1 = ".1.3.6.1.4.1.534.1.4.4.1.4.1"
OID_EATON_ENV_AMBIENT_TEMP = ".1.3.6.1.4.1.534.1.6.1.0"

EATON_OIDS: tuple[str, ...] = (
    OID_EATON_BAT_TIME_REMAINING,
    OID_EATON_BAT_CAPACITY,
    OID_EATON_OUTPUT_LOAD,
    OID_EATON_OUTPUT_WATTS_1,
    OID_EATON_ENV_AMBIENT_TEMP,
)

_BATTERY_STATUS_MAP: dict[int, str] = {
    1: "unknown",
    2: "normal",
    3: "low",
    4: "depleted",
}

_OUTPUT_SOURCE_MAP: dict[int, str] = {
    1: "other",
    2: "none",
    3: "normal",
    4: "bypass",
    5: "battery",
    6: "booster",
    7: "reducer",
}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(str(val).strip())
    except ValueError:
        return None


def _to_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    try:
        return int(float(str(val).strip()))
    except ValueError:
        return None


class UpsSnmpDriver(BaseDriver):
    """SNMP driver for RFC 1628 UPS-MIB, APC PowerNet-MIB, and Eaton XUPS-MIB devices."""

    driver_name: str = "ups_snmp"

    def __init__(self, snmp_client: SnmpClient | None = None) -> None:
        self._snmp: SnmpClient = snmp_client if snmp_client is not None else PySnmpClient()

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        """Poll UPS telemetry via RFC 1628 UPS-MIB with vendor MIB extensions/fallbacks."""
        if not device.host:
            raise DriverConnectionError(f"UPS device {device.device_id!r} has no host configured")

        config = SnmpConfig.from_device(device)
        vendor = str(device.metadata.get("vendor") or device.vendor or "").strip().lower()
        protocol_used = "snmp_v3" if config.version == "3" else "snmp_v2c"

        oid_values: dict[str, int | str | None] = dict(
            await self._snmp.get_many(device.host, RFC1628_OIDS, config)
        )

        # Check whether any core RFC 1628 scalar is missing.
        core_rfc_missing = any(
            oid_values.get(oid) is None
            for oid in (
                OID_UPS_EST_CHARGE_REMAINING,
                OID_UPS_EST_MINUTES_REMAINING,
                OID_UPS_BATTERY_TEMPERATURE,
                OID_UPS_OUTPUT_VOLTAGE_1,
                OID_UPS_OUTPUT_POWER_1,
                OID_UPS_OUTPUT_PERCENT_LOAD_1,
            )
        )

        if vendor == "apc":
            oid_values.update(await self._snmp.get_many(device.host, APC_OIDS, config))
        elif vendor == "eaton":
            oid_values.update(await self._snmp.get_many(device.host, EATON_OIDS, config))
        elif core_rfc_missing:
            oid_values.update(await self._snmp.get_many(device.host, APC_OIDS, config))
            still_missing = (
                oid_values.get(OID_UPS_EST_CHARGE_REMAINING) is None
                and oid_values.get(OID_APC_BAT_CAPACITY) is None
            ) or (
                oid_values.get(OID_UPS_OUTPUT_POWER_1) is None
                and oid_values.get(OID_APC_OUTPUT_ACTIVE_POWER) is None
            )
            if still_missing:
                oid_values.update(await self._snmp.get_many(device.host, EATON_OIDS, config))

        has_any_value = any(v is not None for v in oid_values.values())
        quality_score = (
            int(DataQuality.LIVE_DIRECT) if has_any_value else int(DataQuality.UNAVAILABLE)
        )

        battery_status_code = _to_int(oid_values.get(OID_UPS_BATTERY_STATUS))
        battery_status = (
            _BATTERY_STATUS_MAP.get(battery_status_code, "unknown")
            if battery_status_code is not None
            else None
        )

        seconds_on_battery = _to_int(oid_values.get(OID_UPS_SECONDS_ON_BATTERY))

        runtime_sec: int | None = None
        est_minutes = _to_int(oid_values.get(OID_UPS_EST_MINUTES_REMAINING))
        if est_minutes is not None and est_minutes >= 0:
            runtime_sec = est_minutes * 60
        else:
            apc_ticks = _to_float(oid_values.get(OID_APC_BAT_RUNTIME_REMAINING))
            if apc_ticks is not None and apc_ticks >= 0.0:
                runtime_sec = int(apc_ticks / 100.0)
            else:
                eaton_sec = _to_int(oid_values.get(OID_EATON_BAT_TIME_REMAINING))
                if eaton_sec is not None and eaton_sec >= 0:
                    runtime_sec = eaton_sec

        battery_charge_pct = _to_float(oid_values.get(OID_UPS_EST_CHARGE_REMAINING))
        if battery_charge_pct is None:
            battery_charge_pct = _to_float(oid_values.get(OID_APC_BAT_CAPACITY))
        if battery_charge_pct is None:
            battery_charge_pct = _to_float(oid_values.get(OID_EATON_BAT_CAPACITY))
        if battery_charge_pct is not None:
            battery_charge_pct = max(0.0, min(100.0, battery_charge_pct))

        raw_bat_v = _to_float(oid_values.get(OID_UPS_BATTERY_VOLTAGE))
        battery_volts = raw_bat_v / 10.0 if raw_bat_v is not None and raw_bat_v >= 0.0 else None

        temp_c = _to_float(oid_values.get(OID_UPS_BATTERY_TEMPERATURE))
        if temp_c is None:
            temp_c = _to_float(oid_values.get(OID_APC_BAT_TEMPERATURE))
        if temp_c is None:
            temp_c = _to_float(oid_values.get(OID_EATON_ENV_AMBIENT_TEMP))

        raw_in_freq = _to_float(oid_values.get(OID_UPS_INPUT_FREQUENCY_1))
        input_freq_hz = (
            raw_in_freq / 10.0 if raw_in_freq is not None and raw_in_freq >= 0.0 else None
        )

        input_volts = _to_float(oid_values.get(OID_UPS_INPUT_VOLTAGE_1))
        if input_volts is None:
            input_volts = _to_float(oid_values.get(OID_APC_INPUT_LINE_VOLTAGE))
        if input_volts is not None and input_volts < 0.0:
            input_volts = None

        raw_in_amps = _to_float(oid_values.get(OID_UPS_INPUT_CURRENT_1))
        input_amps = raw_in_amps / 10.0 if raw_in_amps is not None and raw_in_amps >= 0.0 else None

        output_source_code = _to_int(oid_values.get(OID_UPS_OUTPUT_SOURCE))
        ups_output_source = (
            _OUTPUT_SOURCE_MAP.get(output_source_code, "other")
            if output_source_code is not None
            else None
        )

        raw_out_freq = _to_float(oid_values.get(OID_UPS_OUTPUT_FREQUENCY))
        output_freq_hz = (
            raw_out_freq / 10.0 if raw_out_freq is not None and raw_out_freq >= 0.0 else None
        )
        frequency_hz = output_freq_hz if output_freq_hz is not None else input_freq_hz

        output_volts = _to_float(oid_values.get(OID_UPS_OUTPUT_VOLTAGE_1))
        if output_volts is None:
            output_volts = _to_float(oid_values.get(OID_APC_OUTPUT_VOLTAGE))
        if output_volts is not None and output_volts < 0.0:
            output_volts = None
        volts = output_volts if output_volts is not None else input_volts

        raw_out_amps = _to_float(oid_values.get(OID_UPS_OUTPUT_CURRENT_1))
        output_amps = (
            raw_out_amps / 10.0 if raw_out_amps is not None and raw_out_amps >= 0.0 else None
        )
        amps = output_amps if output_amps is not None else input_amps

        watts = _to_float(oid_values.get(OID_UPS_OUTPUT_POWER_1))
        if watts is None:
            watts = _to_float(oid_values.get(OID_APC_OUTPUT_ACTIVE_POWER))
        if watts is None:
            watts = _to_float(oid_values.get(OID_EATON_OUTPUT_WATTS_1))
        if watts is not None and watts < 0.0:
            watts = None

        load_pct = _to_float(oid_values.get(OID_UPS_OUTPUT_PERCENT_LOAD_1))
        if load_pct is None:
            load_pct = _to_float(oid_values.get(OID_APC_OUTPUT_LOAD))
        if load_pct is None:
            load_pct = _to_float(oid_values.get(OID_EATON_OUTPUT_LOAD))

        va: float | None = None
        if volts is not None and amps is not None and volts > 0.0 and amps >= 0.0:
            va = volts * amps

        power_factor: float | None = None
        if watts is not None and va is not None and va > 0.0:
            power_factor = min(1.0, max(0.0, watts / va))

        if battery_status is None and battery_charge_pct is not None:
            if battery_charge_pct <= 0.0:
                battery_status = "depleted"
            elif battery_charge_pct < 25.0:
                battery_status = "low"
            else:
                battery_status = "normal"

        subcomponents: list[SubComponent] = []
        if any(
            x is not None
            for x in (battery_status, battery_volts, battery_charge_pct, runtime_sec, temp_c)
        ):
            subcomponents.append(
                SubComponent(
                    component_id=f"{device.device_id}-battery",
                    component_type="battery",
                    name="UPS Battery",
                    state=battery_status or "unknown",
                    volts=battery_volts,
                    temp_c=temp_c,
                    quality=quality_score,
                )
            )

        alarms: list[DeviceAlarm] = []
        if output_source_code == 5 or ups_output_source == "battery":
            alarms.append(
                DeviceAlarm(
                    code="UPS_ON_BATTERY",
                    severity="critical",
                    message=(
                        "UPS output source is battery"
                        + (
                            f" (on battery for {seconds_on_battery}s)"
                            if seconds_on_battery is not None and seconds_on_battery > 0
                            else ""
                        )
                    ),
                    metric="ups_output_source",
                    value=5.0,
                )
            )

        if battery_charge_pct is not None and battery_charge_pct < 25.0:
            alarms.append(
                DeviceAlarm(
                    code="BATTERY_LOW",
                    severity="critical",
                    message=(
                        f"UPS battery charge {battery_charge_pct:.1f}% "
                        "is below 25.0% critical threshold"
                    ),
                    metric="battery_charge_pct",
                    value=battery_charge_pct,
                    threshold=25.0,
                )
            )

        notes: list[str] = []
        if not has_any_value:
            notes.append("No UPS SNMP OIDs returned values")
        if load_pct is not None:
            notes.append(f"output_load_pct={load_pct:.1f}%")
        if seconds_on_battery is not None and seconds_on_battery > 0:
            notes.append(f"seconds_on_battery={seconds_on_battery}")

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            timestamp_utc=datetime.now(UTC),
            watts=watts,
            va=va,
            volts=volts,
            amps=amps,
            power_factor=power_factor,
            frequency_hz=frequency_hz,
            battery_charge_pct=battery_charge_pct,
            battery_runtime_sec=runtime_sec,
            ups_output_source=ups_output_source,
            temp_c=temp_c,
            subcomponents=subcomponents,
            quality_score=quality_score,
            protocol_used=protocol_used,
            fallback_active=False,
            alarms=alarms,
            notes=notes,
        )

    async def diagnose(self, device: Device) -> DiagnosticReport:
        """Evaluate UPS connectivity, battery health, thermal limits, and recommendations."""
        now = datetime.now(UTC)
        try:
            reading = await self.read_telemetry(device)
        except DriverError as exc:
            return DiagnosticReport(
                device_id=device.device_id,
                timestamp_utc=now,
                healthy=False,
                connectivity_ok=False,
                protocol_used=device.driver,
                fallback_active=False,
                quality_score=int(DataQuality.UNAVAILABLE),
                battery_health="unknown",
                threshold_breaches=[
                    DeviceAlarm(
                        code="DRIVER_UNREACHABLE",
                        severity="critical",
                        message=str(exc) or exc.__class__.__name__,
                    )
                ],
                recommendations=[
                    f"Verify SNMP connectivity and credentials for "
                    f"{device.host or device.device_id}."
                ],
            )

        breaches = list(reading.alarms)
        existing_codes = {alarm.code for alarm in breaches}
        recommendations: list[str] = []

        if reading.temp_c is not None:
            if reading.temp_c >= 38.0 and "THERMAL_CRITICAL" not in existing_codes:
                breaches.append(
                    DeviceAlarm(
                        code="THERMAL_CRITICAL",
                        severity="critical",
                        message=(
                            f"UPS battery temperature {reading.temp_c:.1f} C "
                            "exceeds critical 38.0 C threshold"
                        ),
                        metric="temp_c",
                        value=reading.temp_c,
                        threshold=38.0,
                    )
                )
            elif reading.temp_c >= 32.0 and "THERMAL_WARNING" not in existing_codes:
                breaches.append(
                    DeviceAlarm(
                        code="THERMAL_WARNING",
                        severity="warning",
                        message=(
                            f"UPS battery temperature {reading.temp_c:.1f} C "
                            "exceeds warning 32.0 C threshold"
                        ),
                        metric="temp_c",
                        value=reading.temp_c,
                        threshold=32.0,
                    )
                )

        battery_health = "unknown"
        for sc in reading.subcomponents:
            if sc.component_type == "battery" and sc.state in (
                "normal",
                "low",
                "depleted",
                "unknown",
            ):
                battery_health = sc.state
                break

        if battery_health == "unknown" and reading.battery_charge_pct is not None:
            if reading.battery_charge_pct <= 0.0:
                battery_health = "depleted"
            elif reading.battery_charge_pct < 25.0:
                battery_health = "low"
            else:
                battery_health = "normal"

        if (
            battery_health in ("low", "depleted")
            and reading.battery_charge_pct is not None
            and reading.battery_charge_pct < 25.0
            and "BATTERY_LOW" not in existing_codes
        ):
            breaches.append(
                DeviceAlarm(
                    code="BATTERY_LOW",
                    severity="critical",
                    message=(
                        f"UPS battery charge {reading.battery_charge_pct:.1f}% "
                        "is below 25.0% critical threshold"
                    ),
                    metric="battery_charge_pct",
                    value=reading.battery_charge_pct,
                    threshold=25.0,
                )
            )

        if reading.ups_output_source == "battery":
            recommendations.append(
                "UPS is operating on battery; inspect upstream mains feed and "
                "prepare graceful load shedding."
            )
        elif reading.ups_output_source == "bypass":
            recommendations.append(
                "UPS is in bypass mode; inspect inverter status and restore protected conditioning."
            )

        if battery_health == "depleted":
            recommendations.append(
                "UPS battery pack is depleted; replace battery cells or "
                "verify charger circuit immediately."
            )
        elif battery_health == "low":
            recommendations.append(
                "UPS battery charge is low (<25%); inspect battery health and "
                "shed non-critical rack loads."
            )
        elif battery_health == "unknown":
            recommendations.append(
                "UPS battery status is unknown; verify RFC 1628 / vendor MIB OIDs "
                "and battery self-test."
            )

        if reading.battery_runtime_sec is not None and reading.battery_runtime_sec < 900:
            recommendations.append(
                f"Remaining UPS runtime is {reading.battery_runtime_sec}s (<15 min); "
                "prioritize critical workloads or start backup generation."
            )

        if reading.temp_c is not None and reading.temp_c >= 32.0:
            recommendations.append(
                "Elevated UPS battery temperature degrades cell lifespan; "
                "inspect rack cooling and ventilation."
            )

        if reading.quality_score == int(DataQuality.UNAVAILABLE):
            recommendations.append(
                "No UPS SNMP metrics returned; verify community string, "
                "SNMPv3 credentials, and MIB support."
            )

        has_critical = any(alarm.severity == "critical" for alarm in breaches)
        connectivity_ok = reading.quality_score > int(DataQuality.UNAVAILABLE)
        is_healthy = (
            connectivity_ok and not has_critical and battery_health not in ("low", "depleted")
        )
        return DiagnosticReport(
            device_id=device.device_id,
            timestamp_utc=reading.timestamp_utc,
            healthy=is_healthy,
            connectivity_ok=connectivity_ok,
            protocol_used=reading.protocol_used,
            fallback_active=reading.fallback_active,
            quality_score=reading.quality_score,
            battery_health=battery_health,
            threshold_breaches=breaches,
            recommendations=recommendations,
        )


__all__ = ["UpsSnmpDriver"]
