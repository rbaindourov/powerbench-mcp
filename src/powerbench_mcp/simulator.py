"""Deterministic `--mock` facility simulator with 6 devices and 5 fault scenarios."""

from __future__ import annotations

import copy
import math
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from powerbench_mcp.models import (
    ControlResult,
    DataQuality,
    Device,
    DeviceAlarm,
    DiagnosticReport,
    FaultScenario,
    OutletControlAction,
    OutletObservedState,
    Rack,
    ServerPowerAction,
    Site,
    SubComponent,
    TelemetryReading,
)

_OUTLET_WATT_STEP = 300.0
_OUTLET_AMP_STEP = 1.44
_NOMINAL_VOLTAGE = 208.0
_PHASE_NAMES: tuple[str, str, str] = ("L1", "L2", "L3")


@dataclass
class _MockDeviceState:
    watts: float | None = None
    va: float | None = None
    kwh: float | None = None
    volts: float | None = None
    amps: float | None = None
    power_factor: float | None = None
    frequency_hz: float | None = None
    power_cap_watts: float | None = None
    battery_charge_pct: float | None = None
    battery_runtime_sec: int | None = None
    ups_output_source: str | None = None
    input_volts: float | None = None
    server_power_state: str | None = None
    temp_c: float | None = None
    humidity_pct: float | None = None
    carbon_intensity_gco2_kwh: float | None = 320.0
    phases: dict[str, SubComponent] = field(default_factory=dict)
    outlets: dict[int, OutletObservedState] = field(default_factory=dict)
    quality_score: int = int(DataQuality.SIMULATED)
    protocol_used: str = "mock_simulator"
    fallback_active: bool = False
    alarms: list[DeviceAlarm] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _build_default_topology() -> tuple[Site, dict[str, Rack], dict[str, Device]]:
    site = Site(
        site_id="site-dc1",
        name="Primary Facility",
        region_zone="US-CAL-CISO",
        facility_overhead_watts=400.0,
        default_carbon_intensity_gco2_kwh=320.0,
        racks=["rack-a1", "rack-b1"],
    )
    racks = {
        "rack-a1": Rack(
            rack_id="rack-a1",
            site_id="site-dc1",
            name="Rack A1 (AI Compute)",
            row="A",
            rated_kw=20.0,
            cooling_overhead_ratio=0.28,
            device_ids=["ups-apc-01", "pdu-raritan-01", "srv-gpu-01", "sw-nexus-01"],
        ),
        "rack-b1": Rack(
            rack_id="rack-b1",
            site_id="site-dc1",
            name="Rack B1 (Cluster Compute)",
            row="B",
            rated_kw=15.0,
            cooling_overhead_ratio=0.25,
            device_ids=["pdu-sentry-01", "host-linux-01"],
        ),
    }
    devices = {
        "ups-apc-01": Device(
            device_id="ups-apc-01",
            site_id="site-dc1",
            rack_id="rack-a1",
            name="APC Smart-UPS 10kVA",
            device_type="ups",
            driver="ups_snmp",
            vendor="apc",
            model="Smart-UPS SRT 10000",
            host="ups-a1.lab.local",
            capabilities=["measure_power", "battery_telemetry", "thermal"],
            power_role="ups",
            rated_watts=10000.0,
        ),
        "pdu-raritan-01": Device(
            device_id="pdu-raritan-01",
            site_id="site-dc1",
            rack_id="rack-a1",
            name="Raritan PX3 3-Phase PDU",
            device_type="pdu",
            driver="pdu_smart",
            vendor="raritan",
            model="PX3-5493V",
            host="pdu-raritan-a1.lab.local",
            capabilities=["measure_power", "three_phase", "outlet_control", "thermal"],
            power_role="distribution",
            rated_watts=17300.0,
        ),
        "pdu-sentry-01": Device(
            device_id="pdu-sentry-01",
            site_id="site-dc1",
            rack_id="rack-b1",
            name="ServerTech Sentry3 3-Phase PDU",
            device_type="pdu",
            driver="pdu_smart",
            vendor="servertech",
            model="CW-24V2",
            host="pdu-sentry-b1.lab.local",
            capabilities=["measure_power", "three_phase", "outlet_control"],
            power_role="distribution",
            rated_watts=14400.0,
        ),
        "srv-gpu-01": Device(
            device_id="srv-gpu-01",
            site_id="site-dc1",
            rack_id="rack-a1",
            name="8xGPU AI Compute Node",
            device_type="server",
            driver="redfish_bmc",
            vendor="supermicro",
            model="AS-4125GS-TNRT",
            host="bmc-gpu-01.lab.local",
            capabilities=["measure_power", "redfish_power", "power_cap", "thermal"],
            power_role="it_load",
            rated_watts=6000.0,
            max_power_cap_watts=6000.0,
        ),
        "sw-nexus-01": Device(
            device_id="sw-nexus-01",
            site_id="site-dc1",
            rack_id="rack-a1",
            name="Cisco Nexus 93180YC-FX3",
            device_type="switch",
            driver="cisco_switch",
            vendor="cisco",
            model="N9K-C93180YC-FX3",
            host="nexus-a1.lab.local",
            capabilities=["measure_power", "thermal", "carbon_aware"],
            power_role="network",
            rated_watts=1100.0,
        ),
        "host-linux-01": Device(
            device_id="host-linux-01",
            site_id="site-dc1",
            rack_id="rack-b1",
            name="Bare-Metal Xeon Cluster Host",
            device_type="linux_host",
            driver="linux_host",
            vendor="linux",
            model="Xeon Bare-Metal",
            host="localhost",
            capabilities=["measure_power", "power_cap", "thermal", "host_rapl"],
            power_role="it_load",
            rated_watts=300.0,
            max_power_cap_watts=300.0,
        ),
    }
    return site, racks, devices


def _make_phase_subcomponent(
    device_id: str,
    phase: str,
    amps: float,
    volts: float = _NOMINAL_VOLTAGE,
    pf: float = 0.97,
    quality: int = int(DataQuality.SIMULATED),
) -> SubComponent:
    literal_phase: Any = phase
    va = round(volts * amps, 2)
    watts = round(va * pf, 2)
    return SubComponent(
        component_id=f"{device_id}-{phase}",
        component_type="phase",
        name=f"Phase {phase}",
        phase=literal_phase,
        watts=watts,
        va=va,
        volts=volts,
        amps=round(amps, 3),
        power_factor=pf,
        quality=quality,
    )


def _baseline_states() -> dict[str, _MockDeviceState]:
    return {
        "ups-apc-01": _MockDeviceState(
            watts=4200.0,
            va=4420.0,
            volts=208.0,
            amps=21.2,
            power_factor=0.95,
            frequency_hz=59.98,
            battery_charge_pct=100.0,
            battery_runtime_sec=2820,
            ups_output_source="normal",
            input_volts=208.0,
            temp_c=24.5,
        ),
        "pdu-raritan-01": _MockDeviceState(
            watts=4180.0,
            va=4310.0,
            volts=208.0,
            amps=20.1,
            power_factor=0.97,
            frequency_hz=60.0,
            temp_c=26.1,
            humidity_pct=43.0,
            phases={
                "L1": _make_phase_subcomponent("pdu-raritan-01", "L1", 6.8),
                "L2": _make_phase_subcomponent("pdu-raritan-01", "L2", 6.7),
                "L3": _make_phase_subcomponent("pdu-raritan-01", "L3", 6.6),
            },
            outlets={i: "on" for i in range(1, 9)},
        ),
        "pdu-sentry-01": _MockDeviceState(
            watts=2150.0,
            va=2216.0,
            volts=208.0,
            amps=10.3,
            power_factor=0.97,
            frequency_hz=60.0,
            phases={
                "L1": _make_phase_subcomponent("pdu-sentry-01", "L1", 3.5),
                "L2": _make_phase_subcomponent("pdu-sentry-01", "L2", 3.4),
                "L3": _make_phase_subcomponent("pdu-sentry-01", "L3", 3.4),
            },
            outlets={i: "on" for i in range(1, 9)},
        ),
        "srv-gpu-01": _MockDeviceState(
            watts=2400.0,
            volts=208.0,
            power_cap_watts=4500.0,
            server_power_state="On",
            temp_c=27.0,
        ),
        "sw-nexus-01": _MockDeviceState(
            watts=380.0,
            kwh=912.4,
            power_factor=0.95,
            temp_c=28.2,
            carbon_intensity_gco2_kwh=320.0,
        ),
        "host-linux-01": _MockDeviceState(
            watts=145.0,
            power_cap_watts=250.0,
            temp_c=39.5,
        ),
    }


class MockFacilitySimulator:
    """In-memory deterministic DCIM facility simulator with fault injection and control."""

    def __init__(self) -> None:
        site, racks, devices = _build_default_topology()
        self.site: Site = site
        self.racks: dict[str, Rack] = racks
        self.devices: dict[str, Device] = devices
        self._lock = threading.Lock()
        self._active_scenario: FaultScenario = "normal"
        self._states: dict[str, _MockDeviceState] = _baseline_states()

    @property
    def active_scenario(self) -> FaultScenario:
        with self._lock:
            return self._active_scenario

    def _build_reading(self, device_id: str, state: _MockDeviceState) -> TelemetryReading:
        dev = self.devices[device_id]
        phases: dict[Any, SubComponent] = {}
        for p_name, p_sc in state.phases.items():
            phases[p_name] = p_sc.model_copy(update={"quality": state.quality_score})

        subcomponents: list[SubComponent] = []
        if dev.device_type == "ups":
            bat_state = "battery" if state.ups_output_source == "battery" else "normal"
            subcomponents.append(
                SubComponent(
                    component_id=f"{device_id}-battery",
                    component_type="battery",
                    name="UPS Battery",
                    state=bat_state,
                    temp_c=state.temp_c,
                    quality=state.quality_score,
                )
            )
        elif dev.device_type == "pdu":
            for outlet_num, outlet_state in sorted(state.outlets.items()):
                subcomponents.append(
                    SubComponent(
                        component_id=f"{device_id}-outlet-{outlet_num}",
                        component_type="outlet",
                        name=f"Outlet {outlet_num}",
                        outlet_number=outlet_num,
                        state=outlet_state,
                        quality=state.quality_score,
                    )
                )
        elif dev.device_type == "server":
            subcomponents.append(
                SubComponent(
                    component_id=f"{device_id}-inlet",
                    component_type="inlet_sensor",
                    name="System Inlet Temp",
                    temp_c=state.temp_c,
                    state=state.server_power_state,
                    quality=state.quality_score,
                )
            )
        elif dev.device_type == "linux_host":
            subcomponents.append(
                SubComponent(
                    component_id="intel-rapl:0",
                    component_type="rapl_domain",
                    name="package-0",
                    watts=state.watts,
                    quality=state.quality_score,
                )
            )

        notes = list(state.notes)
        if dev.device_type == "ups" and state.input_volts is not None:
            notes.append(f"input_volts={state.input_volts:.1f}V")
        if dev.device_type == "server" and state.server_power_state is not None:
            notes.append(f"power_state={state.server_power_state}")

        return TelemetryReading(
            device_id=dev.device_id,
            site_id=dev.site_id,
            rack_id=dev.rack_id,
            device_type=dev.device_type,
            power_role=dev.power_role,
            timestamp_utc=datetime.now(UTC),
            watts=state.watts,
            va=state.va,
            kwh=state.kwh,
            volts=state.volts,
            amps=state.amps,
            power_factor=state.power_factor,
            frequency_hz=state.frequency_hz,
            power_cap_watts=state.power_cap_watts,
            battery_charge_pct=state.battery_charge_pct,
            battery_runtime_sec=state.battery_runtime_sec,
            ups_output_source=state.ups_output_source,
            temp_c=state.temp_c,
            humidity_pct=state.humidity_pct,
            carbon_intensity_gco2_kwh=state.carbon_intensity_gco2_kwh,
            phases=phases,
            subcomponents=subcomponents,
            quality_score=state.quality_score,
            protocol_used=state.protocol_used,
            fallback_active=state.fallback_active,
            alarms=copy.deepcopy(state.alarms),
            notes=notes,
        )

    def peek_telemetry(self, device_id: str) -> TelemetryReading:
        """Read current simulated telemetry without advancing fault timers."""
        with self._lock:
            if device_id not in self.devices:
                raise ValueError(f"Unknown device_id: {device_id!r}")
            return self._build_reading(device_id, self._states[device_id])

    def get_power_telemetry(self, device_id: str) -> TelemetryReading:
        """Read simulated telemetry (advancing `mains_failure` UPS runtime countdown)."""
        with self._lock:
            if device_id not in self.devices:
                raise ValueError(f"Unknown device_id: {device_id!r}")
            state = self._states[device_id]
            reading = self._build_reading(device_id, state)
            if (
                device_id == "ups-apc-01"
                and self._active_scenario == "mains_failure"
                and state.battery_runtime_sec is not None
            ):
                state.battery_runtime_sec = max(0, state.battery_runtime_sec - 30)
            return reading

    def diagnose_device(self, device_id: str) -> DiagnosticReport:
        """Evaluate simulated device health, alarms, and recommendations."""
        reading = self.peek_telemetry(device_id)
        breaches = list(reading.alarms)
        existing_codes = {alarm.code for alarm in breaches}
        recommendations: list[str] = []

        if reading.temp_c is not None:
            if reading.temp_c >= 38.0 and "THERMAL_CRITICAL" not in existing_codes:
                if device_id != "host-linux-01" or self._active_scenario == "thermal_runaway":
                    breaches.append(
                        DeviceAlarm(
                            code="THERMAL_CRITICAL",
                            severity="critical",
                            message=(
                                f"Temperature {reading.temp_c:.1f} C exceeds critical "
                                "38.0 C threshold"
                            ),
                            metric="temp_c",
                            value=reading.temp_c,
                            threshold=38.0,
                        )
                    )
            elif (
                reading.temp_c >= 32.0
                and "THERMAL_WARNING" not in existing_codes
                and "THERMAL_CRITICAL" not in existing_codes
            ):
                breaches.append(
                    DeviceAlarm(
                        code="THERMAL_WARNING",
                        severity="warning",
                        message=(
                            f"Temperature {reading.temp_c:.1f} C exceeds warning 32.0 C threshold"
                        ),
                        metric="temp_c",
                        value=reading.temp_c,
                        threshold=32.0,
                    )
                )

        battery_health: str | None = None
        if reading.ups_output_source is not None or reading.battery_charge_pct is not None:
            if (
                reading.battery_charge_pct is not None and reading.battery_charge_pct < 25.0
            ) or reading.ups_output_source == "battery":
                battery_health = "critical"
            elif reading.battery_charge_pct is not None and reading.battery_charge_pct < 75.0:
                battery_health = "degraded"
            else:
                battery_health = "good"

        if reading.fallback_active:
            recommendations.append(
                "Primary JSON-RPC timed out; verify PDU HTTPS endpoint and network latency."
            )
        if reading.ups_output_source == "battery":
            recommendations.append(
                "UPS operating on battery; inspect mains feed and shed non-critical loads."
            )
        if any(a.code.startswith("PHASE_") for a in breaches):
            recommendations.append("Rebalance single-phase PDU outlets across L1, L2, and L3.")
        if any(a.code.startswith("THERMAL_") for a in breaches):
            recommendations.append(
                "Inspect rack airflow, blanking panels, and CRAC cooling setpoint."
            )

        has_critical = any(alarm.severity == "critical" for alarm in breaches)
        return DiagnosticReport(
            device_id=device_id,
            timestamp_utc=reading.timestamp_utc,
            healthy=not has_critical,
            connectivity_ok=True,
            protocol_used=reading.protocol_used,
            fallback_active=reading.fallback_active,
            quality_score=reading.quality_score,
            battery_health=battery_health,
            threshold_breaches=breaches,
            recommendations=recommendations,
        )

    def inject_fault(self, scenario: FaultScenario) -> dict[str, Any]:
        """Deterministically apply a fault scenario (or reset back to baseline)."""
        valid: tuple[str, ...] = (
            "normal",
            "reset",
            "mains_failure",
            "phase_imbalance",
            "ai_gpu_ramp",
            "thermal_runaway",
            "snmp_timeout_fallback",
        )
        if scenario not in valid:
            raise ValueError(f"Unknown fault scenario: {scenario!r}")

        with self._lock:
            self._states = _baseline_states()
            if scenario in ("normal", "reset"):
                self._active_scenario = "normal"
                return {
                    "ok": True,
                    "scenario": scenario,
                    "active_scenario": "normal",
                    "affected_devices": list(self.devices.keys()),
                    "message": "Simulator restored to baseline normal state.",
                }

            self._active_scenario = scenario
            affected: list[str] = []

            if scenario == "mains_failure":
                ups = self._states["ups-apc-01"]
                ups.ups_output_source = "battery"
                ups.input_volts = 0.0
                ups.battery_charge_pct = 68.0
                ups.battery_runtime_sec = 840
                ups.alarms.append(
                    DeviceAlarm(
                        code="UPS_ON_BATTERY",
                        severity="critical",
                        message="Mains utility input lost (0.0 V); UPS running on battery",
                        metric="ups_output_source",
                        value=5.0,
                    )
                )
                ups.notes.append("Simulated mains failure active")
                affected = ["ups-apc-01"]

            elif scenario == "phase_imbalance":
                pdu = self._states["pdu-raritan-01"]
                pdu.phases["L1"] = _make_phase_subcomponent("pdu-raritan-01", "L1", 28.4)
                pdu.phases["L2"] = _make_phase_subcomponent("pdu-raritan-01", "L2", 4.2)
                pdu.phases["L3"] = _make_phase_subcomponent("pdu-raritan-01", "L3", 3.9)
                pdu.amps = round(28.4 + 4.2 + 3.9, 2)
                pdu.watts = 7592.0
                pdu.va = round(7592.0 / 0.97, 1)
                pdu.alarms.extend(
                    [
                        DeviceAlarm(
                            code="PHASE_OVERLOAD_L1",
                            severity="critical",
                            message="Phase L1 current 28.40 A exceeds 24.0 A breaker warning",
                            metric="phase_L1_amps",
                            value=28.4,
                            threshold=24.0,
                        ),
                        DeviceAlarm(
                            code="PHASE_IMBALANCE",
                            severity="warning",
                            message="3-phase current imbalance 133.4% exceeds 25.0% threshold",
                            metric="phase_imbalance_pct",
                            value=133.4,
                            threshold=25.0,
                        ),
                    ]
                )
                affected = ["pdu-raritan-01"]

            elif scenario == "ai_gpu_ramp":
                srv = self._states["srv-gpu-01"]
                srv.watts = 14800.0
                srv.temp_c = 36.5
                srv.alarms.append(
                    DeviceAlarm(
                        code="AI_WORKLOAD_SURGE",
                        severity="warning",
                        message="GPU cluster training surge raised node draw to 14800 W",
                        metric="watts",
                        value=14800.0,
                        threshold=6000.0,
                    )
                )

                pdu = self._states["pdu-raritan-01"]
                pdu.watts = 18100.0
                pdu.va = round(18100.0 / 0.97, 1)
                pdu.amps = round(29.1 + 29.0 + 28.9, 2)
                pdu.temp_c = 33.8
                pdu.phases["L1"] = _make_phase_subcomponent("pdu-raritan-01", "L1", 29.1)
                pdu.phases["L2"] = _make_phase_subcomponent("pdu-raritan-01", "L2", 29.0)
                pdu.phases["L3"] = _make_phase_subcomponent("pdu-raritan-01", "L3", 28.9)
                pdu.alarms.append(
                    DeviceAlarm(
                        code="HIGH_RACK_LOAD",
                        severity="warning",
                        message="Rack A1 PDU load climbed to 18100 W (90.5% of 20 kW rating)",
                        metric="watts",
                        value=18100.0,
                        threshold=16000.0,
                    )
                )

                ups = self._states["ups-apc-01"]
                ups.watts = 18250.0
                ups.va = round(18250.0 / 0.95, 1)
                ups.amps = round(18250.0 / 208.0, 1)
                ups.battery_runtime_sec = 720
                affected = ["srv-gpu-01", "pdu-raritan-01", "ups-apc-01"]

            elif scenario == "thermal_runaway":
                srv = self._states["srv-gpu-01"]
                srv.temp_c = 39.4
                srv.alarms.append(
                    DeviceAlarm(
                        code="THERMAL_CRITICAL",
                        severity="critical",
                        message="Server inlet temperature 39.4 C exceeds critical 38.0 C limit",
                        metric="temp_c",
                        value=39.4,
                        threshold=38.0,
                    )
                )

                sw = self._states["sw-nexus-01"]
                sw.temp_c = 35.8
                sw.alarms.append(
                    DeviceAlarm(
                        code="THERMAL_WARNING",
                        severity="warning",
                        message="Switch intake temperature 35.8 C exceeds warning 32.0 C limit",
                        metric="temp_c",
                        value=35.8,
                        threshold=32.0,
                    )
                )

                pdu = self._states["pdu-raritan-01"]
                pdu.temp_c = 34.2
                pdu.alarms.append(
                    DeviceAlarm(
                        code="THERMAL_WARNING",
                        severity="warning",
                        message="PDU ambient temperature 34.2 C exceeds warning 32.0 C limit",
                        metric="temp_c",
                        value=34.2,
                        threshold=32.0,
                    )
                )
                affected = ["srv-gpu-01", "sw-nexus-01", "pdu-raritan-01"]

            elif scenario == "snmp_timeout_fallback":
                pdu = self._states["pdu-raritan-01"]
                pdu.protocol_used = "snmp_v2c_fallback"
                pdu.fallback_active = True
                pdu.quality_score = int(DataQuality.FALLBACK_PROTOCOL)
                for phase_key, sc in list(pdu.phases.items()):
                    pdu.phases[phase_key] = sc.model_copy(
                        update={"quality": int(DataQuality.FALLBACK_PROTOCOL)}
                    )
                pdu.alarms.append(
                    DeviceAlarm(
                        code="REST_TIMEOUT_SNMP_FALLBACK",
                        severity="warning",
                        message="Primary HTTPS JSON-RPC timed out; fell back to PDU2-MIB SNMPv2c",
                    )
                )
                pdu.notes.append("Primary JSON-RPC failed; fell back to PDU2-MIB SNMP")
                affected = ["pdu-raritan-01"]

            return {
                "ok": True,
                "scenario": scenario,
                "active_scenario": self._active_scenario,
                "affected_devices": affected,
                "message": f"Injected fault scenario {scenario!r} on {affected}",
            }

    def set_outlet_state(
        self,
        device_id: str,
        outlet_id: str,
        state: OutletControlAction,
    ) -> ControlResult:
        """Mutate simulated PDU outlet state, wattage, and mapped phase amperage."""
        try:
            outlet_num = int(str(outlet_id).strip())
        except ValueError as exc:
            raise ValueError(f"Invalid outlet_id {outlet_id!r}: must be 1..8") from exc
        if outlet_num < 1 or outlet_num > 8:
            raise ValueError(f"Invalid outlet_id {outlet_id!r}: must be between 1 and 8")

        with self._lock:
            dev_state = self._states[device_id]
            prev_state: OutletObservedState = dev_state.outlets.get(outlet_num, "unknown")
            target_state: OutletObservedState = "on" if state in ("on", "cycle") else "off"
            phase_name = _PHASE_NAMES[(outlet_num - 1) % 3]

            delta_sign = 0.0
            if prev_state == "on" and target_state == "off":
                delta_sign = -1.0
            elif prev_state == "off" and target_state == "on":
                delta_sign = 1.0

            dev_state.outlets[outlet_num] = target_state
            if delta_sign != 0.0:
                curr_w = dev_state.watts if dev_state.watts is not None else 0.0
                new_w = max(0.0, round(curr_w + delta_sign * _OUTLET_WATT_STEP, 2))
                dev_state.watts = new_w
                pf = dev_state.power_factor or 0.97
                dev_state.va = round(new_w / pf, 2) if pf > 0 else new_w

                if phase_name in dev_state.phases:
                    p_sc = dev_state.phases[phase_name]
                    curr_a = p_sc.amps if p_sc.amps is not None else 0.0
                    new_a = max(0.0, round(curr_a + delta_sign * _OUTLET_AMP_STEP, 3))
                    dev_state.phases[phase_name] = _make_phase_subcomponent(
                        device_id,
                        phase_name,
                        new_a,
                        volts=p_sc.volts or _NOMINAL_VOLTAGE,
                        pf=pf,
                        quality=dev_state.quality_score,
                    )
                total_amps = sum(p.amps for p in dev_state.phases.values() if p.amps is not None)
                dev_state.amps = round(total_amps, 3)

            return ControlResult(
                ok=True,
                device_id=device_id,
                action=state,
                target=str(outlet_num),
                previous_state=prev_state,
                new_state=target_state,
                audit_id="",
                message=(
                    f"Simulated outlet {outlet_num} on {device_id} set to {target_state!r} "
                    f"(action={state!r}, phase={phase_name})"
                ),
            )

    def set_server_power_state(
        self,
        device_id: str,
        action: ServerPowerAction,
    ) -> ControlResult:
        """Mutate simulated server power state and active wattage."""
        with self._lock:
            dev_state = self._states[device_id]
            prev_state = dev_state.server_power_state or "On"
            if action == "graceful_shutdown":
                new_state = "Off"
                dev_state.watts = 0.0
            else:
                new_state = "On"
                base_watts = 2400.0
                if dev_state.power_cap_watts is not None:
                    base_watts = min(base_watts, dev_state.power_cap_watts)
                dev_state.watts = base_watts
            dev_state.server_power_state = new_state

            return ControlResult(
                ok=True,
                device_id=device_id,
                action=action,
                target=device_id,
                previous_state=prev_state,
                new_state=new_state,
                audit_id="",
                message=(
                    f"Simulated server {device_id} power action {action!r} -> {new_state} "
                    f"({dev_state.watts:.1f} W)"
                ),
            )

    def set_power_cap(self, device_id: str, watts: float) -> ControlResult:
        """Validate and apply a simulated power cap on a server or Linux host."""
        dev = self.devices[device_id]
        if not math.isfinite(watts) or watts <= 0.0:
            return ControlResult(
                ok=False,
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                previous_state=None,
                new_state=None,
                audit_id="",
                message=f"Power cap must be a finite number > 0 W, got {watts}",
            )
        if dev.max_power_cap_watts is not None and watts > dev.max_power_cap_watts:
            return ControlResult(
                ok=False,
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                previous_state=None,
                new_state=None,
                audit_id="",
                message=(
                    f"Requested power cap {watts} W exceeds max_power_cap_watts "
                    f"({dev.max_power_cap_watts} W)"
                ),
            )

        with self._lock:
            dev_state = self._states[device_id]
            prev_cap = (
                f"{dev_state.power_cap_watts:.1f}"
                if dev_state.power_cap_watts is not None
                else None
            )
            dev_state.power_cap_watts = float(watts)
            if dev_state.watts is not None and dev_state.watts > watts:
                dev_state.watts = float(watts)

            return ControlResult(
                ok=True,
                device_id=device_id,
                action="set_power_cap",
                target=device_id,
                previous_state=prev_cap,
                new_state=f"{watts:.1f}",
                audit_id="",
                message=f"Simulated power cap on {device_id} set to {watts:.1f} W",
            )


__all__ = ["MockFacilitySimulator"]
