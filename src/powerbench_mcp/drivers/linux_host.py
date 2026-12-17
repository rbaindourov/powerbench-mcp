"""Linux bare-metal host driver: Intel RAPL, hwmon sysfs sensors, and optional ipmitool."""

from __future__ import annotations

import asyncio
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

from powerbench_mcp.drivers.base import (
    BaseDriver,
    DriverError,
    DriverPermissionError,
    DriverUnsupportedError,
)
from powerbench_mcp.models import (
    ControlResult,
    DataQuality,
    Device,
    SubComponent,
    TelemetryReading,
)

_INDEX_RE = re.compile(r"^[a-z]+(\d+)_input$")
_IPMI_DCMI_POWER_RE = re.compile(
    r"Instantaneous power reading:\s*([-+]?\d+(?:\.\d+)?)\s*Watts?",
    re.IGNORECASE,
)
_IPMI_CHASSIS_RE = re.compile(r"Chassis Power is\s+(\S+)", re.IGNORECASE)
_IPMI_SDR_TEMP_RE = re.compile(
    r"^([^|]+)\|\s*([-+]?\d+(?:\.\d+)?)\s*degrees\s*C\b",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass
class _RaplDomainInfo:
    path: Path
    name: str
    is_subdomain: bool
    max_energy_range_uj: int | None
    power_limit_uw: int | None
    max_power_uw: int | None


def _read_text_safe(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_int_safe(path: Path) -> int | None:
    raw = _read_text_safe(path)
    if raw is None or not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _extract_sensor_index(filename: str) -> str | None:
    match = _INDEX_RE.match(filename)
    return match.group(1) if match else None


class LinuxHostDriver(BaseDriver):
    """Driver for Linux hosts via `/sys/class/powercap`, `/sys/class/hwmon`, and `ipmitool`."""

    driver_name: str = "linux_host"

    def __init__(self) -> None:
        # key: "{device_id}:{domain_path}" -> (monotonic_sec, energy_uj)
        self._rapl_samples: dict[str, tuple[float, int]] = {}

    @staticmethod
    def _discover_rapl_domains(rapl_base: Path) -> list[_RaplDomainInfo]:
        if not rapl_base.is_dir():
            return []
        domains: list[_RaplDomainInfo] = []
        for entry in sorted(rapl_base.glob("intel-rapl*"), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            # `/sys/class/powercap/intel-rapl` is the parent controller dir (no `name`/`energy_uj`)
            name_val = _read_text_safe(entry / "name")
            has_energy = (entry / "energy_uj").exists()
            has_limit = (entry / "constraint_0_power_limit_uw").exists()
            if name_val is None and not has_energy and not has_limit:
                continue
            domain_name = name_val or entry.name
            colon_count = entry.name.count(":")
            is_subdomain = colon_count >= 2
            domains.append(
                _RaplDomainInfo(
                    path=entry,
                    name=domain_name,
                    is_subdomain=is_subdomain,
                    max_energy_range_uj=_read_int_safe(entry / "max_energy_range_uj"),
                    power_limit_uw=_read_int_safe(entry / "constraint_0_power_limit_uw"),
                    max_power_uw=_read_int_safe(entry / "constraint_0_max_power_uw"),
                )
            )
        return domains

    @staticmethod
    def _compute_rapl_delta_watts(
        prev_t: float,
        prev_uj: int,
        curr_t: float,
        curr_uj: int,
        max_range_uj: int | None,
    ) -> float | None:
        dt_sec = curr_t - prev_t
        if dt_sec <= 0.0:
            return None
        if curr_uj >= prev_uj:
            delta_uj = curr_uj - prev_uj
        elif max_range_uj is not None and max_range_uj > 0:
            delta_uj = (max_range_uj - prev_uj) + curr_uj
        else:
            return None
        return (delta_uj / 1_000_000.0) / dt_sec

    async def _read_rapl(
        self,
        device: Device,
        rapl_base: Path,
    ) -> tuple[float | None, float | None, bool, list[SubComponent], list[str]]:
        domains = self._discover_rapl_domains(rapl_base)
        if not domains:
            return None, None, False, [], []

        notes: list[str] = []
        subcomponents: list[SubComponent] = []
        permission_denied = False

        # First pass: inspect cached samples and take initial energy_uj reads
        cold_reads: dict[str, tuple[float, int]] = {}
        second_reads: dict[str, tuple[float, int]] = {}
        need_cold_sleep = False

        for dom in domains:
            energy_path = dom.path / "energy_uj"
            if not energy_path.exists():
                continue
            sample_key = f"{device.device_id}:{dom.path}"
            try:
                raw_uj = energy_path.read_text(encoding="utf-8").strip()
                val_uj = int(raw_uj)
                now_t = time.monotonic()
            except PermissionError:
                permission_denied = True
                continue
            except (OSError, ValueError):
                continue

            if sample_key in self._rapl_samples:
                second_reads[sample_key] = (now_t, val_uj)
            else:
                cold_reads[sample_key] = (now_t, val_uj)
                need_cold_sleep = True

        if need_cold_sleep:
            await asyncio.sleep(0.1)
            for dom in domains:
                sample_key = f"{device.device_id}:{dom.path}"
                if sample_key not in cold_reads:
                    continue
                energy_path = dom.path / "energy_uj"
                try:
                    raw_uj = energy_path.read_text(encoding="utf-8").strip()
                    val_uj = int(raw_uj)
                    now_t = time.monotonic()
                    second_reads[sample_key] = (now_t, val_uj)
                except PermissionError:
                    permission_denied = True
                except (OSError, ValueError):
                    pass

        if permission_denied:
            notes.append("rapl_energy_permission_denied")

        # Determine top-level domains to aggregate without double-counting subdomains or psys
        top_domains = [d for d in domains if not d.is_subdomain]
        package_domains = [d for d in top_domains if d.name.startswith("package")]
        aggregate_targets = package_domains if package_domains else top_domains
        aggregate_paths = {d.path for d in aggregate_targets}

        total_rapl_watts = 0.0
        has_rapl_watts = False
        power_cap_watts: float | None = None

        for dom in domains:
            if (
                power_cap_watts is None
                and dom.path in aggregate_paths
                and dom.power_limit_uw
                and dom.power_limit_uw > 0
            ):
                power_cap_watts = dom.power_limit_uw / 1_000_000.0

            sample_key = f"{device.device_id}:{dom.path}"
            dom_watts: float | None = None
            if sample_key in second_reads:
                curr_t, curr_uj = second_reads[sample_key]
                prev_sample = (
                    cold_reads[sample_key]
                    if sample_key in cold_reads
                    else self._rapl_samples.get(sample_key)
                )
                if prev_sample is not None:
                    prev_t, prev_uj = prev_sample
                    dom_watts = self._compute_rapl_delta_watts(
                        prev_t,
                        prev_uj,
                        curr_t,
                        curr_uj,
                        dom.max_energy_range_uj,
                    )
                self._rapl_samples[sample_key] = (curr_t, curr_uj)

            if dom_watts is not None and dom.path in aggregate_paths:
                total_rapl_watts += dom_watts
                has_rapl_watts = True

            subcomponents.append(
                SubComponent(
                    component_id=dom.path.name,
                    component_type="rapl_domain",
                    name=dom.name,
                    watts=dom_watts,
                    quality=(
                        int(DataQuality.DERIVED)
                        if dom_watts is not None
                        else int(DataQuality.UNAVAILABLE)
                    ),
                )
            )

        if power_cap_watts is None:
            for dom in domains:
                if dom.power_limit_uw and dom.power_limit_uw > 0:
                    power_cap_watts = dom.power_limit_uw / 1_000_000.0
                    break

        return (
            total_rapl_watts if has_rapl_watts else None,
            power_cap_watts,
            permission_denied,
            subcomponents,
            notes,
        )

    @staticmethod
    def _read_hwmon(
        hwmon_base: Path,
    ) -> tuple[float | None, float | None, list[SubComponent]]:
        if not hwmon_base.is_dir():
            return None, None, []

        subcomponents: list[SubComponent] = []
        package_temps: list[float] = []
        coretemp_temps: list[float] = []
        all_temps: list[float] = []
        total_hwmon_watts = 0.0
        has_hwmon_watts = False

        for hwmon_dir in sorted(hwmon_base.glob("hwmon*"), key=lambda p: p.name):
            if not hwmon_dir.is_dir():
                continue
            chip_name = _read_text_safe(hwmon_dir / "name") or hwmon_dir.name
            chip_lower = chip_name.lower()

            for entry in sorted(hwmon_dir.iterdir(), key=lambda p: p.name):
                fname = entry.name
                if not fname.endswith("_input"):
                    continue
                idx = _extract_sensor_index(fname)
                if idx is None:
                    continue
                raw_val = _read_int_safe(entry)
                if raw_val is None:
                    continue

                if fname.startswith("temp"):
                    label = (
                        _read_text_safe(hwmon_dir / f"temp{idx}_label") or f"{chip_name} temp{idx}"
                    )
                    temp_val = raw_val / 1000.0
                    all_temps.append(temp_val)
                    label_lower = label.lower()
                    if any(tok in chip_lower for tok in ("coretemp", "k10temp", "zenpower")):
                        coretemp_temps.append(temp_val)
                        if any(tok in label_lower for tok in ("package", "tctl", "tdie")):
                            package_temps.append(temp_val)
                    subcomponents.append(
                        SubComponent(
                            component_id=f"{hwmon_dir.name}-temp{idx}",
                            component_type="inlet_sensor",
                            name=label,
                            temp_c=temp_val,
                            quality=int(DataQuality.LIVE_DIRECT),
                        )
                    )
                elif fname.startswith("power"):
                    label = (
                        _read_text_safe(hwmon_dir / f"power{idx}_label")
                        or f"{chip_name} power{idx}"
                    )
                    watts_val = raw_val / 1_000_000.0
                    if watts_val >= 0.0:
                        total_hwmon_watts += watts_val
                        has_hwmon_watts = True
                        subcomponents.append(
                            SubComponent(
                                component_id=f"{hwmon_dir.name}-power{idx}",
                                component_type="psu",
                                name=label,
                                watts=watts_val,
                                quality=int(DataQuality.LIVE_DIRECT),
                            )
                        )
                elif fname.startswith("fan"):
                    label = (
                        _read_text_safe(hwmon_dir / f"fan{idx}_label") or f"{chip_name} fan{idx}"
                    )
                    rpm_val = float(raw_val)
                    if rpm_val >= 0.0:
                        subcomponents.append(
                            SubComponent(
                                component_id=f"{hwmon_dir.name}-fan{idx}",
                                component_type="inlet_sensor",
                                name=label,
                                rpm=rpm_val,
                                quality=int(DataQuality.LIVE_DIRECT),
                            )
                        )
                elif fname.startswith("curr"):
                    label = (
                        _read_text_safe(hwmon_dir / f"curr{idx}_label") or f"{chip_name} curr{idx}"
                    )
                    amps_val = raw_val / 1000.0
                    if amps_val >= 0.0:
                        subcomponents.append(
                            SubComponent(
                                component_id=f"{hwmon_dir.name}-curr{idx}",
                                component_type="psu",
                                name=label,
                                amps=amps_val,
                                quality=int(DataQuality.LIVE_DIRECT),
                            )
                        )
                elif fname.startswith("in"):
                    label = _read_text_safe(hwmon_dir / f"in{idx}_label") or f"{chip_name} in{idx}"
                    volts_val = raw_val / 1000.0
                    if volts_val >= 0.0:
                        subcomponents.append(
                            SubComponent(
                                component_id=f"{hwmon_dir.name}-in{idx}",
                                component_type="psu",
                                name=label,
                                volts=volts_val,
                                quality=int(DataQuality.LIVE_DIRECT),
                            )
                        )

        temp_c: float | None = None
        if package_temps:
            temp_c = max(package_temps)
        elif coretemp_temps:
            temp_c = max(coretemp_temps)
        elif all_temps:
            temp_c = max(all_temps)

        return (
            temp_c,
            total_hwmon_watts if has_hwmon_watts else None,
            subcomponents,
        )

    @staticmethod
    async def _run_ipmitool(device: Device, args: list[str]) -> str | None:
        cmd: list[str] = ["ipmitool"]
        ipmi_host = device.metadata.get("ipmi_host")
        if ipmi_host is not None and str(ipmi_host).strip():
            cmd.extend(["-I", "lanplus", "-H", str(ipmi_host).strip()])
            ipmi_user = device.metadata.get("ipmi_username")
            if ipmi_user is not None and str(ipmi_user).strip():
                cmd.extend(["-U", str(ipmi_user).strip()])
            ipmi_pass = device.metadata.get("ipmi_password")
            if ipmi_pass is not None:
                cmd.extend(["-P", str(ipmi_pass)])
        cmd.extend(args)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        except (FileNotFoundError, OSError, TimeoutError):
            return None

        if proc.returncode != 0:
            return None
        return stdout_b.decode("utf-8", errors="replace")

    async def _read_ipmi(
        self,
        device: Device,
    ) -> tuple[float | None, float | None, list[str]]:
        if not bool(device.metadata.get("enable_ipmi", True)):
            return None, None, []

        dcmi_out = await self._run_ipmitool(device, ["dcmi", "power", "reading"])
        ipmi_watts: float | None = None
        ipmi_temp: float | None = None
        notes: list[str] = []

        if dcmi_out:
            match = _IPMI_DCMI_POWER_RE.search(dcmi_out)
            if match:
                parsed = float(match.group(1))
                if parsed >= 0.0:
                    ipmi_watts = parsed

        # Only query sdr/chassis if dcmi succeeded or explicit remote ipmi_host is set
        has_remote_bmc = bool(
            device.metadata.get("ipmi_host") and str(device.metadata.get("ipmi_host")).strip()
        )
        if dcmi_out is not None or has_remote_bmc:
            chassis_out = await self._run_ipmitool(device, ["chassis", "power", "status"])
            if chassis_out:
                c_match = _IPMI_CHASSIS_RE.search(chassis_out)
                if c_match:
                    notes.append(f"ipmi_chassis_power={c_match.group(1).lower()}")

            sdr_out = await self._run_ipmitool(device, ["sdr"])
            if sdr_out:
                temps: list[float] = []
                inlet_temps: list[float] = []
                for name, val_str in _IPMI_SDR_TEMP_RE.findall(sdr_out):
                    t_val = float(val_str)
                    temps.append(t_val)
                    if "inlet" in name.lower() or "ambient" in name.lower():
                        inlet_temps.append(t_val)
                if inlet_temps:
                    ipmi_temp = max(inlet_temps)
                elif temps:
                    ipmi_temp = max(temps)

        return ipmi_watts, ipmi_temp, notes

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        rapl_base = Path(str(device.metadata.get("rapl_base_path", "/sys/class/powercap")))
        hwmon_base = Path(str(device.metadata.get("hwmon_base_path", "/sys/class/hwmon")))

        rapl_watts, power_cap_watts, rapl_perm_denied, rapl_subs, notes = await self._read_rapl(
            device, rapl_base
        )
        hwmon_temp_c, hwmon_watts, hwmon_subs = self._read_hwmon(hwmon_base)

        ipmi_watts: float | None = None
        ipmi_temp_c: float | None = None
        ipmi_notes: list[str] = []
        if rapl_watts is None or bool(device.metadata.get("ipmi_host")):
            ipmi_watts, ipmi_temp_c, ipmi_notes = await self._read_ipmi(device)
        notes.extend(ipmi_notes)

        subcomponents = [*rapl_subs, *hwmon_subs]
        temp_c = hwmon_temp_c if hwmon_temp_c is not None else ipmi_temp_c

        watts: float | None = None
        protocol_used = "linux_sysfs"
        fallback_active = False
        quality_score = int(DataQuality.DERIVED)

        if rapl_watts is not None:
            watts = rapl_watts
            protocol_used = "linux_rapl"
            quality_score = int(DataQuality.DERIVED)
        elif hwmon_watts is not None:
            watts = hwmon_watts
            protocol_used = "linux_hwmon_fallback" if rapl_perm_denied else "linux_hwmon"
            fallback_active = rapl_perm_denied
            quality_score = (
                int(DataQuality.FALLBACK_PROTOCOL)
                if rapl_perm_denied
                else int(DataQuality.LIVE_DIRECT)
            )
            if rapl_perm_denied:
                notes.append("Using hwmon power*_input fallback after RAPL PermissionError")
        elif ipmi_watts is not None:
            watts = ipmi_watts
            protocol_used = "ipmitool_dcmi_fallback" if rapl_perm_denied else "ipmitool_dcmi"
            fallback_active = rapl_perm_denied
            quality_score = (
                int(DataQuality.FALLBACK_PROTOCOL)
                if rapl_perm_denied
                else int(DataQuality.LIVE_DIRECT)
            )
            if rapl_perm_denied:
                notes.append("Using ipmitool dcmi fallback after RAPL PermissionError")
        else:
            fallback_active = rapl_perm_denied
            if rapl_perm_denied:
                quality_score = (
                    int(DataQuality.FALLBACK_PROTOCOL)
                    if (temp_c is not None or hwmon_subs)
                    else int(DataQuality.UNAVAILABLE)
                )
            elif temp_c is not None or subcomponents:
                quality_score = int(DataQuality.LIVE_DIRECT)
            else:
                quality_score = int(DataQuality.UNAVAILABLE)
                notes.append("No readable RAPL, hwmon, or IPMI sensors found")

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            watts=watts,
            power_cap_watts=power_cap_watts,
            temp_c=temp_c,
            subcomponents=subcomponents,
            quality_score=quality_score,
            protocol_used=protocol_used,
            fallback_active=fallback_active,
            notes=notes,
        )

    async def set_power_cap(
        self,
        device: Device,
        watts: float,
    ) -> ControlResult:
        if not math.isfinite(watts):
            raise ValueError("Power cap must be a finite positive wattage")
        if watts <= 0.0:
            raise ValueError(f"Power cap must be > 0 Watts, got {watts}")

        rapl_base = Path(str(device.metadata.get("rapl_base_path", "/sys/class/powercap")))
        domains = self._discover_rapl_domains(rapl_base)
        writable_domains = [d for d in domains if (d.path / "constraint_0_power_limit_uw").exists()]
        if not writable_domains:
            raise DriverUnsupportedError(
                f"No RAPL constraint_0_power_limit_uw found under {rapl_base}"
            )

        package_domains = [
            d for d in writable_domains if not d.is_subdomain and d.name.startswith("package")
        ]
        target_dom = package_domains[0] if package_domains else writable_domains[0]

        max_cap_watts: float | None = device.max_power_cap_watts
        if max_cap_watts is None and target_dom.max_power_uw and target_dom.max_power_uw > 0:
            max_cap_watts = target_dom.max_power_uw / 1_000_000.0
        if max_cap_watts is not None and watts > max_cap_watts:
            raise ValueError(
                f"Requested power cap {watts} W exceeds limit ({max_cap_watts} W) "
                f"on {device.device_id!r}"
            )

        limit_path = target_dom.path / "constraint_0_power_limit_uw"
        prev_uw = _read_int_safe(limit_path)
        prev_str = f"{prev_uw / 1_000_000.0:.2f}" if prev_uw is not None else None
        new_uw = int(watts * 1_000_000)

        try:
            limit_path.write_text(str(new_uw), encoding="utf-8")
        except PermissionError as exc:
            raise DriverPermissionError(
                f"Permission denied writing RAPL power cap to {limit_path}: {exc}"
            ) from exc
        except OSError as exc:
            raise DriverError(f"Failed to write RAPL power cap to {limit_path}: {exc}") from exc

        return ControlResult(
            ok=True,
            device_id=device.device_id,
            action="set_power_cap",
            target=target_dom.name,
            previous_state=prev_str,
            new_state=f"{watts:.2f}",
            audit_id="",
            message=(f"Set RAPL {target_dom.name} power limit to {new_uw} uW ({watts:.2f} W)"),
        )


__all__ = ["LinuxHostDriver"]
