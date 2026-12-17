"""Base driver interface and clean-room exception hierarchy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, datetime

from powerbench_mcp.models import (
    ControlResult,
    DataQuality,
    Device,
    DeviceAlarm,
    DiagnosticReport,
    OutletControlAction,
    ServerPowerAction,
    TelemetryReading,
)


class DriverError(Exception):
    """Base exception for all hardware driver failures."""


class DriverConnectionError(DriverError):
    """Transport, socket, or network connectivity failure."""


class DriverTimeoutError(DriverError):
    """Protocol request timed out waiting for device response."""


class DriverAuthError(DriverError):
    """Authentication or authorization failure (bad community/USM/token/credentials)."""


class DriverUnsupportedError(DriverError):
    """Requested capability or control action is unsupported by this driver/device."""


class DriverPermissionError(DriverError):
    """Local OS or device permission error (e.g., non-root RAPL energy_uj access)."""


class BaseDriver(ABC):
    """Abstract base class implemented by all facility telemetry/control drivers."""

    driver_name: str = "base"

    @abstractmethod
    async def read_telemetry(self, device: Device) -> TelemetryReading:
        """Read normalized telemetry from the given device."""

    async def diagnose(self, device: Device) -> DiagnosticReport:
        """Run connectivity, threshold, and battery diagnostics for a device."""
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
                battery_health=None,
                threshold_breaches=[
                    DeviceAlarm(
                        code="DRIVER_UNREACHABLE",
                        severity="critical",
                        message=str(exc) or exc.__class__.__name__,
                    )
                ],
                recommendations=[
                    f"Verify connectivity and credentials for {device.host or device.device_id}."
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
                            f"Temperature {reading.temp_c:.1f} C exceeds critical 38.0 C threshold"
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
                            f"Temperature {reading.temp_c:.1f} C exceeds warning 32.0 C threshold"
                        ),
                        metric="temp_c",
                        value=reading.temp_c,
                        threshold=32.0,
                    )
                )

        battery_health: str | None = None
        if reading.battery_charge_pct is not None or reading.ups_output_source is not None:
            if (
                reading.battery_charge_pct is not None and reading.battery_charge_pct < 25.0
            ) or reading.ups_output_source == "battery":
                battery_health = "critical"
                if (
                    reading.battery_charge_pct is not None
                    and reading.battery_charge_pct < 25.0
                    and "BATTERY_LOW" not in existing_codes
                ):
                    breaches.append(
                        DeviceAlarm(
                            code="BATTERY_LOW",
                            severity="critical",
                            message=(
                                f"Battery charge {reading.battery_charge_pct:.1f}% "
                                "below 25.0% critical threshold"
                            ),
                            metric="battery_charge_pct",
                            value=reading.battery_charge_pct,
                            threshold=25.0,
                        )
                    )
            elif reading.battery_charge_pct is not None and reading.battery_charge_pct < 75.0:
                battery_health = "degraded"
            else:
                battery_health = "good"

        if reading.fallback_active:
            recommendations.append(
                "Primary protocol failed; inspect REST/primary endpoint and network latency."
            )
        if reading.temp_c is not None and reading.temp_c >= 32.0:
            recommendations.append("Inspect rack airflow, blanking panels, and cooling setpoint.")
        if battery_health in ("critical", "degraded"):
            recommendations.append("Inspect UPS mains input and battery pack health immediately.")
        if reading.quality_score == int(DataQuality.UNAVAILABLE):
            recommendations.append(
                "Telemetry unavailable; verify device SNMP/Redfish/host sensor permissions."
            )

        has_critical = any(alarm.severity == "critical" for alarm in breaches)
        connectivity_ok = reading.quality_score > int(DataQuality.UNAVAILABLE)
        return DiagnosticReport(
            device_id=device.device_id,
            timestamp_utc=reading.timestamp_utc,
            healthy=connectivity_ok and not has_critical,
            connectivity_ok=connectivity_ok,
            protocol_used=reading.protocol_used,
            fallback_active=reading.fallback_active,
            quality_score=reading.quality_score,
            battery_health=battery_health,
            threshold_breaches=breaches,
            recommendations=recommendations,
        )

    async def set_outlet_state(
        self,
        device: Device,
        outlet_id: str,
        state: OutletControlAction,
    ) -> ControlResult:
        """Control a PDU outlet state (override in PDU drivers)."""
        raise DriverUnsupportedError(
            f"Driver {self.driver_name!r} does not support outlet control on {device.device_id!r}"
        )

    async def set_power_state(
        self,
        device: Device,
        action: ServerPowerAction,
    ) -> ControlResult:
        """Control a server/host power state (override in BMC drivers)."""
        raise DriverUnsupportedError(
            f"Driver {self.driver_name!r} does not support power control on {device.device_id!r}"
        )

    async def set_power_cap(
        self,
        device: Device,
        watts: float,
    ) -> ControlResult:
        """Set a power cap in Watts (override in Redfish/Linux RAPL drivers)."""
        raise DriverUnsupportedError(
            f"Driver {self.driver_name!r} does not support power capping on {device.device_id!r}"
        )

    async def close(self) -> None:
        """Release any underlying sockets or HTTP clients."""
        return None


__all__ = [
    "BaseDriver",
    "DriverAuthError",
    "DriverConnectionError",
    "DriverError",
    "DriverPermissionError",
    "DriverTimeoutError",
    "DriverUnsupportedError",
]
