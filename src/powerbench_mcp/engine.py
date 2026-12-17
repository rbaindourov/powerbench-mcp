"""Core TelemetryEngine orchestrating drivers, mock simulator, rollups, and audit logs."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from powerbench_mcp.audit import AuditLogger
from powerbench_mcp.config import PowerbenchConfig
from powerbench_mcp.drivers.base import (
    BaseDriver,
    DriverError,
    DriverPermissionError,
    DriverUnsupportedError,
)
from powerbench_mcp.drivers.carbon import ElectricityMapsClient
from powerbench_mcp.drivers.cisco_switch import CiscoSwitchDriver
from powerbench_mcp.drivers.linux_host import LinuxHostDriver
from powerbench_mcp.drivers.pdu_smart import SmartPduDriver
from powerbench_mcp.drivers.redfish_bmc import RedfishBmcDriver
from powerbench_mcp.drivers.ups_snmp import UpsSnmpDriver
from powerbench_mcp.models import (
    Capability,
    ControlResult,
    DataQuality,
    Device,
    DeviceAlarm,
    DiagnosticReport,
    FaultScenario,
    OutletControlAction,
    Rack,
    RackRollup,
    ServerPowerAction,
    Site,
    TelemetryReading,
    compute_co2e_kg_hr,
    compute_phase_imbalance_pct,
    compute_pue_estimate,
)
from powerbench_mcp.simulator import MockFacilitySimulator

_PER_DEVICE_TIMEOUT_SEC = 10.0


class TelemetryEngine:
    """Unified telemetry, rollup, diagnostics, and audited control engine."""

    def __init__(
        self,
        config: PowerbenchConfig | None = None,
        *,
        mock: bool = False,
        audit_logger: AuditLogger | None = None,
        simulator: MockFacilitySimulator | None = None,
        drivers: Mapping[str, BaseDriver] | None = None,
        carbon_client: ElectricityMapsClient | None = None,
        audit_log_path: Path | str | None = None,
    ) -> None:
        self.mock: bool = mock
        self.mode: Literal["mock", "live"] = "mock" if mock else "live"
        self.config: PowerbenchConfig | None = config

        resolved_audit_path = audit_log_path or (
            config.audit_log_path if config is not None else None
        )
        self.audit: AuditLogger = (
            audit_logger if audit_logger is not None else AuditLogger(log_path=resolved_audit_path)
        )
        self.audit_logger: AuditLogger = self.audit

        if self.mock:
            self.simulator: MockFacilitySimulator | None = (
                simulator if simulator is not None else MockFacilitySimulator()
            )
            self.site: Site = self.simulator.site
            self.racks: dict[str, Rack] = dict(self.simulator.racks)
            self.devices: dict[str, Device] = dict(self.simulator.devices)
            self._carbon: ElectricityMapsClient = (
                carbon_client
                if carbon_client is not None
                else ElectricityMapsClient(
                    default_zone=self.site.region_zone,
                    default_intensity=self.site.default_carbon_intensity_gco2_kwh,
                )
            )
            self._owns_carbon = carbon_client is None
            self._drivers: dict[str, BaseDriver] = {}
        else:
            if config is None:
                raise ValueError("PowerbenchConfig is required when mock=False")
            self.simulator = None
            self.site = config.site
            self.racks = {rack.rack_id: rack for rack in config.racks}
            self.devices = {dev.device_id: dev for dev in config.devices}
            self._carbon = (
                carbon_client
                if carbon_client is not None
                else ElectricityMapsClient(
                    api_key=config.carbon.electricity_maps_api_key,
                    default_zone=config.carbon.zone or config.site.region_zone,
                    default_intensity=config.site.default_carbon_intensity_gco2_kwh,
                    cache_ttl_sec=config.carbon.cache_ttl_sec,
                )
            )
            self._owns_carbon = carbon_client is None
            if drivers is not None:
                self._drivers = dict(drivers)
            else:
                self._drivers = {
                    "ups_snmp": UpsSnmpDriver(),
                    "pdu_smart": SmartPduDriver(),
                    "redfish_bmc": RedfishBmcDriver(),
                    "cisco_switch": CiscoSwitchDriver(carbon_client=self._carbon),
                    "linux_host": LinuxHostDriver(),
                }

        self._cached_readings: dict[str, TelemetryReading] = {}
        self._cached_rollups: dict[str, RackRollup] = {}
        self._last_carbon_intensity: float = self.site.default_carbon_intensity_gco2_kwh

    def list_devices(
        self,
        rack_id: str | None = None,
        device_type: str | None = None,
    ) -> list[Device]:
        """List configured/simulated devices optionally filtered by rack_id and device_type."""
        result: list[Device] = []
        for device in self.devices.values():
            if rack_id is not None and device.rack_id != rack_id:
                continue
            if device_type is not None and device.device_type != device_type:
                continue
            result.append(device)
        return result

    async def _resolve_carbon_intensity(self, zone: str | None = None) -> float:
        if self.mock:
            return self.site.default_carbon_intensity_gco2_kwh
        resolved_zone = (
            zone
            or (self.config.carbon.zone if self.config is not None else None)
            or self.site.region_zone
        )
        intensity, _ = await self._carbon.get_carbon_intensity(
            zone=resolved_zone,
            default_intensity=self.site.default_carbon_intensity_gco2_kwh,
        )
        self._last_carbon_intensity = intensity
        return intensity

    def _enrich_reading_carbon(
        self,
        reading: TelemetryReading,
        carbon_intensity: float,
    ) -> TelemetryReading:
        ci = (
            reading.carbon_intensity_gco2_kwh
            if reading.carbon_intensity_gco2_kwh is not None
            else carbon_intensity
        )
        co2e = reading.estimated_co2e_kg_hr
        if co2e is None and reading.watts is not None:
            co2e = compute_co2e_kg_hr(reading.watts, ci)
        if reading.carbon_intensity_gco2_kwh is None or reading.estimated_co2e_kg_hr is None:
            return reading.model_copy(
                update={
                    "carbon_intensity_gco2_kwh": ci,
                    "estimated_co2e_kg_hr": co2e,
                }
            )
        return reading

    def _make_degraded_reading(
        self,
        device: Device,
        error_msg: str,
    ) -> TelemetryReading:
        cached = self._cached_readings.get(device.device_id)
        if cached is not None and cached.quality_score > int(DataQuality.UNAVAILABLE):
            notes = [*cached.notes, f"Using stale cached reading after error: {error_msg}"]
            alarms = list(cached.alarms)
            if not any(a.code == "TELEMETRY_STALE" for a in alarms):
                alarms.append(
                    DeviceAlarm(
                        code="TELEMETRY_STALE",
                        severity="warning",
                        message=f"Device poll failed ({error_msg}); serving cached reading",
                    )
                )
            return cached.model_copy(
                update={
                    "quality_score": int(DataQuality.CACHED_STALE),
                    "alarms": alarms,
                    "notes": notes,
                }
            )

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            timestamp_utc=datetime.now(UTC),
            quality_score=int(DataQuality.UNAVAILABLE),
            protocol_used=device.driver,
            fallback_active=False,
            alarms=[
                DeviceAlarm(
                    code="DRIVER_UNREACHABLE",
                    severity="critical",
                    message=error_msg,
                )
            ],
            notes=[error_msg],
        )

    async def _poll_single_live_device(
        self,
        device: Device,
        carbon_intensity: float,
    ) -> TelemetryReading:
        driver = self._drivers.get(device.driver)
        if driver is None:
            reading = self._make_degraded_reading(
                device, f"No driver registered for {device.driver!r}"
            )
            self._cached_readings[device.device_id] = reading
            return reading

        try:
            reading = await asyncio.wait_for(
                driver.read_telemetry(device),
                timeout=_PER_DEVICE_TIMEOUT_SEC,
            )
        except TimeoutError:
            reading = self._make_degraded_reading(
                device, f"Telemetry poll timed out after {_PER_DEVICE_TIMEOUT_SEC:.0f}s"
            )
        except DriverError as exc:
            reading = self._make_degraded_reading(device, str(exc) or exc.__class__.__name__)
        except Exception as exc:
            reading = self._make_degraded_reading(device, f"Unexpected driver error: {exc}")
        else:
            reading = self._enrich_reading_carbon(reading, carbon_intensity)

        self._cached_readings[device.device_id] = reading
        return reading

    async def get_power_telemetry(self, device_id: str) -> TelemetryReading:
        """Read normalized telemetry for a single device."""
        if device_id not in self.devices:
            raise ValueError(f"Unknown device_id: {device_id!r}")

        if self.mock:
            assert self.simulator is not None
            return self.simulator.get_power_telemetry(device_id)

        device = self.devices[device_id]
        ci = await self._resolve_carbon_intensity()
        return await self._poll_single_live_device(device, ci)

    def build_rack_rollup(
        self,
        rack_id: str,
        readings: list[TelemetryReading],
        carbon_intensity: float,
    ) -> RackRollup:
        """Aggregate rack readings using strict `power_role` precedence without double-counting."""
        if rack_id not in self.racks:
            raise ValueError(f"Unknown rack_id: {rack_id!r}")
        rack = self.racks[rack_id]

        dist_watts = [
            r.watts for r in readings if r.power_role == "distribution" and r.watts is not None
        ]
        if dist_watts:
            total_it_watts = sum(dist_watts)
        else:
            total_it_watts = sum(
                r.watts
                for r in readings
                if r.power_role in ("it_load", "network") and r.watts is not None
            )

        pue_estimate = compute_pue_estimate(
            total_it_watts=total_it_watts,
            cooling_overhead_ratio=rack.cooling_overhead_ratio,
            site_overhead_watts=self.site.facility_overhead_watts,
            rack_count=max(len(self.racks), 1),
        )
        total_facility_watts = total_it_watts * pue_estimate

        dist_phase_readings = [r for r in readings if r.power_role == "distribution" and r.phases]
        phase_source_readings = (
            dist_phase_readings if dist_phase_readings else [r for r in readings if r.phases]
        )
        phase_amps: dict[str, float] = {}
        for r in phase_source_readings:
            for p_name, p_sc in r.phases.items():
                if p_sc.amps is not None:
                    phase_amps[p_name] = round(phase_amps.get(p_name, 0.0) + p_sc.amps, 3)

        phase_imbalance_pct = compute_phase_imbalance_pct(phase_amps)

        temps = [r.temp_c for r in readings if r.temp_c is not None]
        max_temp_c = max(temps) if temps else None

        ups_runtimes = [
            r.battery_runtime_sec
            for r in readings
            if r.power_role == "ups" and r.battery_runtime_sec is not None
        ]
        ups_runtime_sec = min(ups_runtimes) if ups_runtimes else None

        ci_values = [
            r.carbon_intensity_gco2_kwh for r in readings if r.carbon_intensity_gco2_kwh is not None
        ]
        effective_ci = ci_values[0] if ci_values else carbon_intensity
        estimated_co2e_kg_hr = compute_co2e_kg_hr(total_facility_watts, effective_ci) or 0.0

        min_quality_score = min(
            (r.quality_score for r in readings),
            default=int(DataQuality.UNAVAILABLE),
        )
        active_alarms = [alarm for r in readings for alarm in r.alarms]

        return RackRollup(
            rack_id=rack.rack_id,
            site_id=rack.site_id,
            timestamp_utc=datetime.now(UTC),
            total_it_watts=round(total_it_watts, 3),
            total_facility_watts=round(total_facility_watts, 3),
            pue_estimate=round(pue_estimate, 4),
            phase_amps=phase_amps,
            phase_imbalance_pct=round(phase_imbalance_pct, 3),
            max_temp_c=max_temp_c,
            ups_runtime_sec=ups_runtime_sec,
            carbon_intensity_gco2_kwh=effective_ci,
            estimated_co2e_kg_hr=estimated_co2e_kg_hr,
            min_quality_score=min_quality_score,
            active_alarms=active_alarms,
            devices=readings,
        )

    async def get_rack_rollup(self, rack_id: str) -> RackRollup:
        """Compute power, PUE, phase balance, thermal, and carbon rollup for a rack."""
        if rack_id not in self.racks:
            raise ValueError(f"Unknown rack_id: {rack_id!r}")
        rack = self.racks[rack_id]
        rack_devices = [dev for dev in self.devices.values() if dev.rack_id == rack.rack_id]

        if self.mock:
            assert self.simulator is not None
            readings = [self.simulator.peek_telemetry(dev.device_id) for dev in rack_devices]
            rollup = self.build_rack_rollup(
                rack_id, readings, self.site.default_carbon_intensity_gco2_kwh
            )
            self._cached_rollups[rack_id] = rollup
            return rollup

        ci = await self._resolve_carbon_intensity()
        results = await asyncio.gather(
            *(self._poll_single_live_device(dev, ci) for dev in rack_devices),
            return_exceptions=True,
        )
        readings = []
        for dev, res in zip(rack_devices, results, strict=True):
            if isinstance(res, BaseException):
                readings.append(self._make_degraded_reading(dev, str(res)))
            else:
                readings.append(res)

        rollup = self.build_rack_rollup(rack_id, readings, ci)
        self._cached_rollups[rack_id] = rollup
        return rollup

    async def diagnose_device(self, device_id: str) -> DiagnosticReport:
        """Run connectivity, threshold, and battery diagnostics on a device."""
        if device_id not in self.devices:
            raise ValueError(f"Unknown device_id: {device_id!r}")

        if self.mock:
            assert self.simulator is not None
            return self.simulator.diagnose_device(device_id)

        device = self.devices[device_id]
        driver = self._drivers.get(device.driver)
        if driver is None:
            return DiagnosticReport(
                device_id=device_id,
                timestamp_utc=datetime.now(UTC),
                healthy=False,
                connectivity_ok=False,
                protocol_used=device.driver,
                fallback_active=False,
                quality_score=int(DataQuality.UNAVAILABLE),
                threshold_breaches=[
                    DeviceAlarm(
                        code="DRIVER_UNAVAILABLE",
                        severity="critical",
                        message=f"No driver registered for {device.driver!r}",
                    )
                ],
                recommendations=[f"Verify driver name {device.driver!r} in config."],
            )

        try:
            return await asyncio.wait_for(
                driver.diagnose(device),
                timeout=_PER_DEVICE_TIMEOUT_SEC,
            )
        except TimeoutError:
            return DiagnosticReport(
                device_id=device_id,
                timestamp_utc=datetime.now(UTC),
                healthy=False,
                connectivity_ok=False,
                protocol_used=device.driver,
                fallback_active=False,
                quality_score=int(DataQuality.UNAVAILABLE),
                threshold_breaches=[
                    DeviceAlarm(
                        code="DRIVER_TIMEOUT",
                        severity="critical",
                        message=f"Diagnostic timed out after {_PER_DEVICE_TIMEOUT_SEC:.0f}s",
                    )
                ],
                recommendations=[
                    f"Verify network reachability for {device.host or device.device_id}."
                ],
            )

    def _deny_control(
        self,
        *,
        tool: str,
        device_id: str,
        action: str,
        target: str | None,
        parameters: Mapping[str, Any],
        message: str,
    ) -> ControlResult:
        rec = self.audit.log(
            mode=self.mode,
            tool=tool,
            device_id=device_id,
            target_id=target,
            parameters=parameters,
            outcome="denied",
            message=message,
        )
        return ControlResult(
            ok=False,
            device_id=device_id,
            action=action,
            target=target,
            previous_state=None,
            new_state=None,
            audit_id=rec.audit_id,
            message=message,
        )

    def _check_control_guard(
        self,
        *,
        tool: str,
        device_id: str,
        required_capability: Capability,
        action: str,
        target: str | None,
        parameters: Mapping[str, Any],
    ) -> ControlResult | None:
        device = self.devices.get(device_id)
        if device is None:
            return self._deny_control(
                tool=tool,
                device_id=device_id,
                action=action,
                target=target,
                parameters=parameters,
                message=f"Unknown device_id: {device_id!r}",
            )
        if required_capability not in device.capabilities:
            return self._deny_control(
                tool=tool,
                device_id=device_id,
                action=action,
                target=target,
                parameters=parameters,
                message=(f"Device {device_id!r} lacks required capability {required_capability!r}"),
            )
        return None

    async def set_pdu_outlet_state(
        self,
        device_id: str,
        outlet_id: str,
        state: OutletControlAction,
    ) -> ControlResult:
        """Capability-guarded and audited PDU outlet control."""
        params: dict[str, Any] = {"outlet_id": outlet_id, "state": state}
        denied = self._check_control_guard(
            tool="set_pdu_outlet_state",
            device_id=device_id,
            required_capability="outlet_control",
            action=state,
            target=str(outlet_id),
            parameters=params,
        )
        if denied is not None:
            return denied

        if self.mock:
            assert self.simulator is not None
            try:
                result = self.simulator.set_outlet_state(device_id, outlet_id, state)
            except ValueError as exc:
                return self._deny_control(
                    tool="set_pdu_outlet_state",
                    device_id=device_id,
                    action=state,
                    target=str(outlet_id),
                    parameters=params,
                    message=str(exc),
                )
            rec = self.audit.log(
                mode=self.mode,
                tool="set_pdu_outlet_state",
                device_id=device_id,
                target_id=result.target,
                parameters=params,
                outcome="success",
                message=result.message,
            )
            return result.model_copy(update={"audit_id": rec.audit_id})

        device = self.devices[device_id]
        driver = self._drivers.get(device.driver)
        if driver is None:
            return self._deny_control(
                tool="set_pdu_outlet_state",
                device_id=device_id,
                action=state,
                target=str(outlet_id),
                parameters=params,
                message=f"No driver registered for {device.driver!r}",
            )

        try:
            result = await driver.set_outlet_state(device, outlet_id, state)
        except (ValueError, DriverUnsupportedError, DriverPermissionError) as exc:
            return self._deny_control(
                tool="set_pdu_outlet_state",
                device_id=device_id,
                action=state,
                target=str(outlet_id),
                parameters=params,
                message=str(exc),
            )
        except DriverError as exc:
            rec = self.audit.log(
                mode=self.mode,
                tool="set_pdu_outlet_state",
                device_id=device_id,
                target_id=str(outlet_id),
                parameters=params,
                outcome="error",
                message=str(exc),
            )
            return ControlResult(
                ok=False,
                device_id=device_id,
                action=state,
                target=str(outlet_id),
                audit_id=rec.audit_id,
                message=str(exc),
            )

        rec = self.audit.log(
            mode=self.mode,
            tool="set_pdu_outlet_state",
            device_id=device_id,
            target_id=result.target,
            parameters=params,
            outcome="success" if result.ok else "error",
            message=result.message,
        )
        return result.model_copy(update={"audit_id": rec.audit_id})

    async def set_server_power_state(
        self,
        device_id: str,
        action: ServerPowerAction,
    ) -> ControlResult:
        """Capability-guarded and audited Redfish server power control."""
        params: dict[str, Any] = {"action": action}
        denied = self._check_control_guard(
            tool="set_server_power_state",
            device_id=device_id,
            required_capability="redfish_power",
            action=action,
            target=device_id,
            parameters=params,
        )
        if denied is not None:
            return denied

        if self.mock:
            assert self.simulator is not None
            result = self.simulator.set_server_power_state(device_id, action)
            rec = self.audit.log(
                mode=self.mode,
                tool="set_server_power_state",
                device_id=device_id,
                target_id=result.target,
                parameters=params,
                outcome="success",
                message=result.message,
            )
            return result.model_copy(update={"audit_id": rec.audit_id})

        device = self.devices[device_id]
        driver = self._drivers.get(device.driver)
        if driver is None:
            return self._deny_control(
                tool="set_server_power_state",
                device_id=device_id,
                action=action,
                target=device_id,
                parameters=params,
                message=f"No driver registered for {device.driver!r}",
            )

        try:
            result = await driver.set_power_state(device, action)
        except (ValueError, DriverUnsupportedError, DriverPermissionError) as exc:
            return self._deny_control(
                tool="set_server_power_state",
                device_id=device_id,
                action=action,
                target=device_id,
                parameters=params,
                message=str(exc),
            )
        except DriverError as exc:
            rec = self.audit.log(
                mode=self.mode,
                tool="set_server_power_state",
                device_id=device_id,
                target_id=device_id,
                parameters=params,
                outcome="error",
                message=str(exc),
            )
            return ControlResult(
                ok=False,
                device_id=device_id,
                action=action,
                target=device_id,
                audit_id=rec.audit_id,
                message=str(exc),
            )

        rec = self.audit.log(
            mode=self.mode,
            tool="set_server_power_state",
            device_id=device_id,
            target_id=result.target,
            parameters=params,
            outcome="success" if result.ok else "error",
            message=result.message,
        )
        return result.model_copy(update={"audit_id": rec.audit_id})

    async def set_power_cap(
        self,
        device_id: str,
        watts: float,
    ) -> ControlResult:
        """Capability-guarded and audited server/RAPL power cap control."""
        params: dict[str, Any] = {"watts": watts}
        denied = self._check_control_guard(
            tool="set_power_cap",
            device_id=device_id,
            required_capability="power_cap",
            action="set_power_cap",
            target=device_id,
            parameters=params,
        )
        if denied is not None:
            return denied

        if not math.isfinite(watts) or watts <= 0.0:
            return self._deny_control(
                tool="set_power_cap",
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                parameters=params,
                message=f"Power cap must be a finite number > 0 W, got {watts}",
            )

        if self.mock:
            assert self.simulator is not None
            result = self.simulator.set_power_cap(device_id, watts)
            outcome: Literal["success", "denied"] = "success" if result.ok else "denied"
            rec = self.audit.log(
                mode=self.mode,
                tool="set_power_cap",
                device_id=device_id,
                target_id=result.target,
                parameters=params,
                outcome=outcome,
                message=result.message,
            )
            return result.model_copy(update={"audit_id": rec.audit_id})

        device = self.devices[device_id]
        driver = self._drivers.get(device.driver)
        if driver is None:
            return self._deny_control(
                tool="set_power_cap",
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                parameters=params,
                message=f"No driver registered for {device.driver!r}",
            )

        try:
            result = await driver.set_power_cap(device, watts)
        except (ValueError, DriverUnsupportedError, DriverPermissionError) as exc:
            return self._deny_control(
                tool="set_power_cap",
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                parameters=params,
                message=str(exc),
            )
        except DriverError as exc:
            rec = self.audit.log(
                mode=self.mode,
                tool="set_power_cap",
                device_id=device_id,
                target_id=device_id,
                parameters=params,
                outcome="error",
                message=str(exc),
            )
            return ControlResult(
                ok=False,
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                audit_id=rec.audit_id,
                message=str(exc),
            )

        rec = self.audit.log(
            mode=self.mode,
            tool="set_power_cap",
            device_id=device_id,
            target_id=result.target,
            parameters=params,
            outcome="success" if result.ok else "error",
            message=result.message,
        )
        return result.model_copy(update={"audit_id": rec.audit_id})

    async def inject_fault(self, scenario: FaultScenario) -> dict[str, Any]:
        """Inject a deterministic fault scenario in `--mock` mode (denied in live mode)."""
        if not self.mock:
            msg = "Fault injection is only available when running with --mock"
            rec = self.audit.log(
                mode=self.mode,
                tool="inject_fault",
                device_id="facility",
                target_id=scenario,
                parameters={"scenario": scenario},
                outcome="denied",
                message=msg,
            )
            return {"ok": False, "error": msg, "audit_id": rec.audit_id}

        assert self.simulator is not None
        result = self.simulator.inject_fault(scenario)
        rec = self.audit.log(
            mode=self.mode,
            tool="inject_fault",
            device_id="facility",
            target_id=scenario,
            parameters={"scenario": scenario},
            outcome="success",
            message=str(result.get("message", scenario)),
        )
        return {**result, "audit_id": rec.audit_id}

    async def poll_all(self) -> dict[str, TelemetryReading]:
        """Poll all devices concurrently (10s per-device timeout) and cache readings + rollups."""
        if self.mock:
            assert self.simulator is not None
            readings_map = {
                dev_id: self.simulator.peek_telemetry(dev_id) for dev_id in self.devices
            }
            self._cached_readings = readings_map
            ci = self.site.default_carbon_intensity_gco2_kwh
            for rack_id in self.racks:
                rack_readings = [r for r in readings_map.values() if r.rack_id == rack_id]
                self._cached_rollups[rack_id] = self.build_rack_rollup(rack_id, rack_readings, ci)
            return dict(readings_map)

        ci = await self._resolve_carbon_intensity()
        devices = list(self.devices.values())
        results = await asyncio.gather(
            *(self._poll_single_live_device(dev, ci) for dev in devices),
            return_exceptions=True,
        )
        readings_map = {}
        for dev, res in zip(devices, results, strict=True):
            if isinstance(res, BaseException):
                degraded = self._make_degraded_reading(dev, str(res))
                self._cached_readings[dev.device_id] = degraded
                readings_map[dev.device_id] = degraded
            else:
                readings_map[dev.device_id] = res

        for rack_id in self.racks:
            rack_readings = [r for r in readings_map.values() if r.rack_id == rack_id]
            self._cached_rollups[rack_id] = self.build_rack_rollup(rack_id, rack_readings, ci)
        return readings_map

    def get_cached_snapshot(
        self,
    ) -> tuple[dict[str, TelemetryReading], dict[str, RackRollup]]:
        """Return the latest cached device readings and rack rollups without network I/O."""
        if self.mock and not self._cached_readings and self.simulator is not None:
            readings = {dev_id: self.simulator.peek_telemetry(dev_id) for dev_id in self.devices}
            ci = self.site.default_carbon_intensity_gco2_kwh
            rollups = {
                rack_id: self.build_rack_rollup(
                    rack_id,
                    [r for r in readings.values() if r.rack_id == rack_id],
                    ci,
                )
                for rack_id in self.racks
            }
            return readings, rollups
        return dict(self._cached_readings), dict(self._cached_rollups)

    async def close(self) -> None:
        """Close all live driver clients and carbon HTTP client."""
        for driver in self._drivers.values():
            await driver.close()
        if self._owns_carbon:
            await self._carbon.close()


__all__ = ["TelemetryEngine"]
