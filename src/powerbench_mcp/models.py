"""Canonical Pydantic v2 schema, topology, telemetry, and control models."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

DeviceType = Literal["ups", "pdu", "server", "switch", "linux_host"]

Capability = Literal[
    "measure_power",
    "three_phase",
    "outlet_control",
    "redfish_power",
    "power_cap",
    "battery_telemetry",
    "thermal",
    "carbon_aware",
    "host_rapl",
]

SubComponentType = Literal[
    "phase",
    "outlet",
    "blade",
    "inlet_sensor",
    "psu",
    "battery",
    "rapl_domain",
]

PowerRole = Literal["it_load", "distribution", "ups", "network"]

OutletControlAction = Literal["on", "off", "cycle"]
OutletObservedState = Literal["on", "off", "unknown"]
ServerPowerAction = Literal["on", "graceful_shutdown", "force_restart"]
AlarmSeverity = Literal["info", "warning", "critical"]
FaultScenario = Literal[
    "normal",
    "reset",
    "mains_failure",
    "phase_imbalance",
    "ai_gpu_ramp",
    "thermal_runaway",
    "snmp_timeout_fallback",
]


class DataQuality(IntEnum):
    """Canonical 0-9 data quality classification for telemetry readings."""

    LIVE_DIRECT = 9
    LIVE_AGGREGATED = 8
    DERIVED = 7
    FALLBACK_PROTOCOL = 5
    CACHED_STALE = 2
    SIMULATED = 1
    UNAVAILABLE = 0


def compute_co2e_kg_hr(
    watts: float | None,
    carbon_intensity_gco2_kwh: float | None,
) -> float | None:
    """Compute estimated CO2e emissions rate in kg CO2e/hour."""
    if watts is None or carbon_intensity_gco2_kwh is None:
        return None
    if watts < 0.0 or carbon_intensity_gco2_kwh < 0.0:
        raise ValueError("watts and carbon_intensity_gco2_kwh must be non-negative")
    return (watts / 1000.0) * carbon_intensity_gco2_kwh / 1000.0


def compute_pue_estimate(
    total_it_watts: float,
    cooling_overhead_ratio: float,
    site_overhead_watts: float = 0.0,
    rack_count: int = 1,
) -> float:
    """Compute rack PUE estimate from cooling overhead and shared site facility overhead."""
    site_overhead_share = site_overhead_watts / max(rack_count, 1)
    if total_it_watts > 0.0:
        return max(1.0, 1.0 + cooling_overhead_ratio + (site_overhead_share / total_it_watts))
    return max(1.0, 1.0 + cooling_overhead_ratio)


def compute_phase_imbalance_pct(phase_amps: Mapping[str, float]) -> float:
    """Compute 3-phase current imbalance percentage from populated phase amperages."""
    values = [v for v in phase_amps.values() if v >= 0.0]
    if not values:
        return 0.0
    avg_amps = sum(values) / len(values)
    if avg_amps <= 0.0:
        return 0.0
    return ((max(values) - avg_amps) / avg_amps) * 100.0


class Site(BaseModel):
    """Top-level facility site metadata and carbon defaults."""

    site_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    region_zone: str = "US-CAL-CISO"
    facility_overhead_watts: float = Field(default=0.0, ge=0.0)
    default_carbon_intensity_gco2_kwh: float = Field(default=320.0, ge=0.0)
    racks: list[str] = Field(default_factory=list)


class Rack(BaseModel):
    """Physical rack belonging to a site."""

    rack_id: str = Field(min_length=1)
    site_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    row: str = "A"
    rated_kw: float = Field(default=20.0, gt=0.0)
    cooling_overhead_ratio: float = Field(default=0.28, ge=0.0)
    device_ids: list[str] = Field(default_factory=list)


class SubComponent(BaseModel):
    """Granular device subcomponent (phase, outlet, PSU, inlet sensor, battery, RAPL domain)."""

    component_id: str = Field(min_length=1)
    component_type: SubComponentType
    name: str = Field(min_length=1)
    phase: Literal["L1", "L2", "L3"] | None = None
    outlet_number: int | None = Field(default=None, ge=1)
    state: OutletObservedState | str | None = None
    watts: float | None = Field(default=None, ge=0.0)
    va: float | None = Field(default=None, ge=0.0)
    volts: float | None = Field(default=None, ge=0.0)
    amps: float | None = Field(default=None, ge=0.0)
    power_factor: float | None = Field(default=None, ge=0.0, le=1.0)
    temp_c: float | None = None
    rpm: float | None = Field(default=None, ge=0.0)
    quality: int = Field(default=int(DataQuality.LIVE_DIRECT), ge=0, le=9)


class Device(BaseModel):
    """Managed facility power, cooling, compute, or network device."""

    device_id: str = Field(min_length=1)
    site_id: str = Field(min_length=1)
    rack_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    device_type: DeviceType
    driver: str = Field(min_length=1)
    vendor: str = ""
    model: str = ""
    host: str = ""
    capabilities: list[Capability] = Field(default_factory=list)
    power_role: PowerRole = "it_load"
    rated_watts: float | None = Field(default=None, ge=0.0)
    max_power_cap_watts: float | None = Field(default=None, gt=0.0)
    subcomponents: list[SubComponent] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class DeviceAlarm(BaseModel):
    """Structured device or threshold alarm attached to telemetry/diagnostics."""

    code: str = Field(min_length=1)
    severity: AlarmSeverity
    message: str
    metric: str | None = None
    value: float | None = None
    threshold: float | None = None


class TelemetryReading(BaseModel):
    """Normalized power, thermal, battery, and sustainability telemetry reading."""

    device_id: str = Field(min_length=1)
    site_id: str = Field(min_length=1)
    rack_id: str = Field(min_length=1)
    device_type: DeviceType
    power_role: PowerRole = "it_load"
    timestamp_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))

    watts: float | None = Field(default=None, ge=0.0)
    va: float | None = Field(default=None, ge=0.0)
    kwh: float | None = Field(default=None, ge=0.0)
    volts: float | None = Field(default=None, ge=0.0)
    amps: float | None = Field(default=None, ge=0.0)
    power_factor: float | None = Field(default=None, ge=0.0, le=1.0)
    frequency_hz: float | None = Field(default=None, ge=0.0)

    power_cap_watts: float | None = Field(default=None, ge=0.0)

    battery_charge_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    battery_runtime_sec: int | None = Field(default=None, ge=0)
    ups_output_source: str | None = None

    temp_c: float | None = None
    humidity_pct: float | None = Field(default=None, ge=0.0, le=100.0)

    carbon_intensity_gco2_kwh: float | None = Field(default=None, ge=0.0)
    estimated_co2e_kg_hr: float | None = Field(default=None, ge=0.0)

    phases: dict[Literal["L1", "L2", "L3"], SubComponent] = Field(default_factory=dict)
    subcomponents: list[SubComponent] = Field(default_factory=list)

    quality_score: int = Field(ge=0, le=9)
    protocol_used: str = Field(min_length=1)
    fallback_active: bool = False
    alarms: list[DeviceAlarm] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_disjoint_phases_and_co2e(self) -> TelemetryReading:
        for key, phase_sc in self.phases.items():
            if phase_sc.component_type != "phase":
                raise ValueError(
                    f"phases[{key!r}] must have component_type='phase', "
                    f"got {phase_sc.component_type!r}"
                )
            if phase_sc.phase is not None and phase_sc.phase != key:
                raise ValueError(
                    f"phases[{key!r}] has mismatched SubComponent.phase={phase_sc.phase!r}"
                )
        for sc in self.subcomponents:
            if sc.component_type == "phase":
                raise ValueError(
                    "Phase subcomponents must be stored in TelemetryReading.phases, "
                    "not TelemetryReading.subcomponents"
                )
        if (
            self.estimated_co2e_kg_hr is None
            and self.watts is not None
            and self.carbon_intensity_gco2_kwh is not None
        ):
            self.estimated_co2e_kg_hr = compute_co2e_kg_hr(
                self.watts, self.carbon_intensity_gco2_kwh
            )
        return self


class RackRollup(BaseModel):
    """Aggregated rack-level power, PUE, 3-phase balance, thermal, and carbon summary."""

    rack_id: str = Field(min_length=1)
    site_id: str = Field(min_length=1)
    timestamp_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))
    total_it_watts: float = Field(ge=0.0)
    total_facility_watts: float = Field(ge=0.0)
    pue_estimate: float = Field(ge=1.0)
    phase_amps: dict[str, float] = Field(default_factory=dict)
    phase_imbalance_pct: float = Field(default=0.0, ge=0.0)
    max_temp_c: float | None = None
    ups_runtime_sec: int | None = Field(default=None, ge=0)
    carbon_intensity_gco2_kwh: float = Field(ge=0.0)
    estimated_co2e_kg_hr: float = Field(ge=0.0)
    min_quality_score: int = Field(ge=0, le=9)
    active_alarms: list[DeviceAlarm] = Field(default_factory=list)
    devices: list[TelemetryReading] = Field(default_factory=list)


class DiagnosticReport(BaseModel):
    """Device health, connectivity, threshold, and recommendation report."""

    device_id: str = Field(min_length=1)
    timestamp_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))
    healthy: bool
    connectivity_ok: bool
    protocol_used: str
    fallback_active: bool
    quality_score: int = Field(ge=0, le=9)
    battery_health: str | None = None
    threshold_breaches: list[DeviceAlarm] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)


class ControlResult(BaseModel):
    """Outcome of a device control operation linked to its audit log record."""

    ok: bool
    device_id: str
    action: str
    target: str | None = None
    previous_state: str | None = None
    new_state: str | None = None
    audit_id: str
    message: str


__all__ = [
    "AlarmSeverity",
    "Capability",
    "ControlResult",
    "DataQuality",
    "Device",
    "DeviceAlarm",
    "DeviceType",
    "DiagnosticReport",
    "FaultScenario",
    "OutletControlAction",
    "OutletObservedState",
    "PowerRole",
    "Rack",
    "RackRollup",
    "ServerPowerAction",
    "Site",
    "SubComponent",
    "SubComponentType",
    "TelemetryReading",
    "compute_co2e_kg_hr",
    "compute_phase_imbalance_pct",
    "compute_pue_estimate",
]
