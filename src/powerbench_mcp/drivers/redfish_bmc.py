"""DMTF Redfish BMC power, thermal, reset, and power-capping driver."""

from __future__ import annotations

import math
from typing import Any

import httpx

from powerbench_mcp.drivers.base import (
    BaseDriver,
    DriverAuthError,
    DriverConnectionError,
    DriverError,
    DriverTimeoutError,
    DriverUnsupportedError,
)
from powerbench_mcp.models import (
    ControlResult,
    DataQuality,
    Device,
    DeviceAlarm,
    ServerPowerAction,
    SubComponent,
    TelemetryReading,
)

_RESET_ACTION_MAP: dict[ServerPowerAction, str] = {
    "on": "On",
    "graceful_shutdown": "GracefulShutdown",
    "force_restart": "ForceRestart",
}


def _to_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0.0 else None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class RedfishBmcDriver(BaseDriver):
    """Driver for DMTF Redfish-compliant BMCs (Supermicro, Dell iDRAC, HPE iLO, OpenBMC)."""

    driver_name: str = "redfish_bmc"

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._http_client = http_client
        self._owned_clients: dict[bool, httpx.AsyncClient] = {}
        self._discovered_chassis: dict[tuple[str, str], str] = {}
        self._discovered_systems: dict[tuple[str, str], str] = {}

    def _get_client(self, verify_tls: bool, timeout: float) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        client = self._owned_clients.get(verify_tls)
        if client is None:
            client = httpx.AsyncClient(verify=verify_tls, timeout=timeout)
            self._owned_clients[verify_tls] = client
        return client

    @staticmethod
    def _base_url(device: Device) -> str:
        raw = device.metadata.get("rest_url") or device.host
        if not raw or not str(raw).strip():
            raise DriverConnectionError(
                f"No rest_url or host configured for Redfish device {device.device_id!r}"
            )
        url = str(raw).strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        return url

    @staticmethod
    def _auth_params(device: Device) -> tuple[dict[str, str], httpx.BasicAuth | None]:
        headers: dict[str, str] = {"Accept": "application/json"}
        token = device.metadata.get("token")
        if token is not None and str(token).strip():
            headers["X-Auth-Token"] = str(token).strip()
            return headers, None
        username = device.metadata.get("username")
        if username is not None and str(username).strip():
            password = str(device.metadata.get("password") or "")
            return headers, httpx.BasicAuth(str(username), password)
        return headers, None

    async def _request(
        self,
        device: Device,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        base_url = self._base_url(device)
        verify_tls = bool(device.metadata.get("verify_tls", True))
        timeout = float(device.metadata.get("timeout", 10.0))
        client = self._get_client(verify_tls=verify_tls, timeout=timeout)
        headers, auth = self._auth_params(device)
        if extra_headers:
            headers.update(extra_headers)

        target_url = f"{base_url}{path}"
        try:
            response = await client.request(
                method,
                target_url,
                headers=headers,
                auth=auth,
                json=json_body,
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise DriverTimeoutError(f"Redfish {method} {target_url} timed out: {exc}") from exc
        except httpx.RequestError as exc:
            raise DriverConnectionError(
                f"Redfish {method} {target_url} connection error: {exc}"
            ) from exc

        if response.status_code in (401, 403):
            raise DriverAuthError(
                f"Redfish authentication failed ({response.status_code}) on {target_url}"
            )
        if response.status_code in (404, 405, 501):
            raise DriverUnsupportedError(
                f"Redfish endpoint unsupported ({response.status_code}) on {target_url}"
            )
        if response.status_code >= 400:
            raise DriverError(
                f"Redfish {method} {target_url} failed with HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )
        return response

    async def _resolve_collection_id(
        self,
        device: Device,
        metadata_key: str,
        collection_path: str,
        cache: dict[tuple[str, str], str],
        label: str,
    ) -> str:
        explicit = device.metadata.get(metadata_key)
        if explicit is not None and str(explicit).strip():
            return str(explicit).strip()

        base_url = self._base_url(device)
        cache_key = (device.device_id, base_url)
        if cache_key in cache:
            return cache[cache_key]

        resp = await self._request(device, "GET", collection_path)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise DriverError(
                f"Invalid JSON from Redfish {collection_path} on {device.device_id!r}"
            ) from exc

        members = payload.get("Members") if isinstance(payload, dict) else None
        if not isinstance(members, list) or not members:
            raise DriverError(
                f"No Redfish {label} members discovered at {collection_path} "
                f"on {device.device_id!r}"
            )
        first = members[0]
        odata_id = first.get("@odata.id") if isinstance(first, dict) else None
        if not odata_id or not str(odata_id).strip("/"):
            raise DriverError(
                f"Malformed Redfish {label} member entry at {collection_path} "
                f"on {device.device_id!r}"
            )
        resolved_id = str(odata_id).rstrip("/").split("/")[-1]
        cache[cache_key] = resolved_id
        return resolved_id

    async def _resolve_chassis_id(self, device: Device) -> str:
        return await self._resolve_collection_id(
            device,
            "chassis_id",
            "/redfish/v1/Chassis",
            self._discovered_chassis,
            "Chassis",
        )

    async def _resolve_system_id(self, device: Device) -> str:
        return await self._resolve_collection_id(
            device,
            "system_id",
            "/redfish/v1/Systems",
            self._discovered_systems,
            "Systems",
        )

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        chassis_id = await self._resolve_chassis_id(device)
        power_resp = await self._request(device, "GET", f"/redfish/v1/Chassis/{chassis_id}/Power")
        try:
            power_data = power_resp.json()
        except ValueError as exc:
            raise DriverError(
                f"Invalid JSON from Redfish Power endpoint on {device.device_id!r}"
            ) from exc
        if not isinstance(power_data, dict):
            raise DriverError(f"Unexpected Redfish Power payload type on {device.device_id!r}")

        notes: list[str] = []
        alarms: list[DeviceAlarm] = []
        subcomponents: list[SubComponent] = []

        etag = power_resp.headers.get("ETag") or power_resp.headers.get("etag")
        if etag:
            notes.append(f"redfish_etag={etag}")

        watts: float | None = None
        power_cap_watts: float | None = None
        power_controls = power_data.get("PowerControl")
        if (
            isinstance(power_controls, list)
            and power_controls
            and isinstance(power_controls[0], dict)
        ):
            pc0 = power_controls[0]
            watts = _to_nonneg_float(pc0.get("PowerConsumedWatts"))
            metrics = pc0.get("PowerMetrics")
            if isinstance(metrics, dict):
                avg_w = _to_nonneg_float(metrics.get("AverageConsumedWatts"))
                max_w = _to_nonneg_float(metrics.get("MaxConsumedWatts"))
                if watts is None and avg_w is not None:
                    watts = avg_w
                    notes.append(
                        "PowerConsumedWatts absent; used PowerMetrics.AverageConsumedWatts"
                    )
                if avg_w is not None:
                    notes.append(f"avg_consumed_watts={avg_w:.1f}")
                if max_w is not None:
                    notes.append(f"max_consumed_watts={max_w:.1f}")

            power_limit = pc0.get("PowerLimit")
            if isinstance(power_limit, dict):
                power_cap_watts = _to_nonneg_float(power_limit.get("LimitInWatts"))

        # Parse Voltages[*] for top-level line/rail voltage and optional PSU correlation
        volts: float | None = None
        preferred_volts: float | None = None
        related_volts: dict[str, float] = {}
        voltages_raw = power_data.get("Voltages")
        if isinstance(voltages_raw, list):
            for entry in voltages_raw:
                if not isinstance(entry, dict):
                    continue
                v_status = entry.get("Status")
                if isinstance(v_status, dict) and v_status.get("State") == "Absent":
                    continue
                reading_v = _to_nonneg_float(entry.get("ReadingVolts"))
                if reading_v is None:
                    continue
                if volts is None:
                    volts = reading_v
                v_name = str(entry.get("Name") or "").lower()
                if preferred_volts is None and any(
                    tok in v_name for tok in ("ac", "input", "line", "mains")
                ):
                    preferred_volts = reading_v
                related = entry.get("RelatedItem")
                if isinstance(related, list):
                    for rel in related:
                        if isinstance(rel, dict) and rel.get("@odata.id"):
                            related_volts[str(rel["@odata.id"])] = reading_v
        if preferred_volts is not None:
            volts = preferred_volts

        # Parse PowerSupplies[*] -> SubComponent(component_type="psu")
        psus_raw = power_data.get("PowerSupplies")
        if isinstance(psus_raw, list):
            for idx, psu in enumerate(psus_raw):
                if not isinstance(psu, dict):
                    continue
                member_id = str(psu.get("MemberId") or idx)
                comp_id = member_id if member_id.lower().startswith("psu") else f"psu-{member_id}"
                psu_name = str(psu.get("Name") or f"PSU {member_id}")
                psu_watts = _to_nonneg_float(psu.get("LastPowerOutputWatts"))
                psu_odata_id = str(psu.get("@odata.id") or "")
                psu_volts = _to_nonneg_float(psu.get("LineInputVoltage"))
                if psu_volts is None and psu_odata_id in related_volts:
                    psu_volts = related_volts[psu_odata_id]
                if volts is None and psu_volts is not None:
                    volts = psu_volts

                raw_status = psu.get("Status")
                psu_status = raw_status if isinstance(raw_status, dict) else {}
                state_str = psu_status.get("State")
                health_str = psu_status.get("Health")
                if health_str in ("Critical", "Warning"):
                    alarms.append(
                        DeviceAlarm(
                            code="PSU_FAULT",
                            severity="critical" if health_str == "Critical" else "warning",
                            message=f"Redfish {psu_name} reported health={health_str}",
                            metric="psu_health",
                        )
                    )
                subcomponents.append(
                    SubComponent(
                        component_id=comp_id,
                        component_type="psu",
                        name=psu_name,
                        state=str(state_str) if state_str is not None else None,
                        watts=psu_watts,
                        volts=psu_volts,
                        quality=int(DataQuality.LIVE_DIRECT),
                    )
                )

        # Read Thermal endpoint for Inlet/Ambient temperature and Fan RPMs
        temp_c: float | None = None
        try:
            thermal_resp = await self._request(
                device, "GET", f"/redfish/v1/Chassis/{chassis_id}/Thermal"
            )
            thermal_data = thermal_resp.json()
        except DriverUnsupportedError:
            thermal_data = None
            notes.append("Redfish Thermal endpoint unavailable (HTTP 404/405/501)")
        except ValueError as exc:
            raise DriverError(
                f"Invalid JSON from Redfish Thermal endpoint on {device.device_id!r}"
            ) from exc

        if isinstance(thermal_data, dict):
            temps_raw = thermal_data.get("Temperatures")
            inlet_temps: list[float] = []
            all_temps: list[float] = []
            if isinstance(temps_raw, list):
                for idx, item in enumerate(temps_raw):
                    if not isinstance(item, dict):
                        continue
                    t_status = item.get("Status")
                    if isinstance(t_status, dict) and t_status.get("State") == "Absent":
                        continue
                    t_val = _to_float(item.get("ReadingCelsius"))
                    if t_val is None:
                        continue
                    all_temps.append(t_val)
                    t_name = str(item.get("Name") or f"Temp {idx}")
                    phys_ctx = str(item.get("PhysicalContext") or "").lower()
                    lower_name = t_name.lower()
                    is_inlet = (
                        "inlet" in lower_name
                        or "ambient" in lower_name
                        or phys_ctx in ("intake", "room", "front")
                    )
                    if is_inlet:
                        inlet_temps.append(t_val)
                        member_id = str(item.get("MemberId") or idx)
                        subcomponents.append(
                            SubComponent(
                                component_id=f"temp-{member_id}",
                                component_type="inlet_sensor",
                                name=t_name,
                                temp_c=t_val,
                                quality=int(DataQuality.LIVE_DIRECT),
                            )
                        )
            if inlet_temps:
                temp_c = max(inlet_temps)
            elif all_temps:
                temp_c = max(all_temps)

            fans_raw = thermal_data.get("Fans")
            if isinstance(fans_raw, list):
                for idx, fan in enumerate(fans_raw):
                    if not isinstance(fan, dict):
                        continue
                    raw_status = fan.get("Status")
                    fan_status = raw_status if isinstance(raw_status, dict) else {}
                    if fan_status.get("State") == "Absent":
                        continue
                    reading_units = str(fan.get("ReadingUnits") or "RPM").upper()
                    fan_rpm = (
                        _to_nonneg_float(fan.get("Reading")) if reading_units == "RPM" else None
                    )
                    fan_name = str(fan.get("Name") or f"Fan {idx}")
                    member_id = str(fan.get("MemberId") or idx)
                    health_str = fan_status.get("Health")
                    if health_str == "Critical":
                        alarms.append(
                            DeviceAlarm(
                                code="FAN_FAILURE",
                                severity="critical",
                                message=f"Redfish {fan_name} reported health=Critical",
                                metric="fan_rpm",
                                value=fan_rpm,
                            )
                        )
                    if fan_rpm is not None:
                        subcomponents.append(
                            SubComponent(
                                component_id=f"fan-{member_id}",
                                component_type="inlet_sensor",
                                name=fan_name,
                                state=str(fan_status.get("State"))
                                if fan_status.get("State")
                                else None,
                                rpm=fan_rpm,
                                quality=int(DataQuality.LIVE_DIRECT),
                            )
                        )

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            watts=watts,
            volts=volts,
            power_cap_watts=power_cap_watts,
            temp_c=temp_c,
            subcomponents=subcomponents,
            quality_score=int(DataQuality.LIVE_DIRECT),
            protocol_used="redfish",
            fallback_active=False,
            alarms=alarms,
            notes=notes,
        )

    async def set_power_state(
        self,
        device: Device,
        action: ServerPowerAction,
    ) -> ControlResult:
        reset_type = _RESET_ACTION_MAP.get(action)
        if reset_type is None:
            raise DriverUnsupportedError(
                f"Unsupported Redfish power action {action!r} on {device.device_id!r}"
            )
        system_id = await self._resolve_system_id(device)
        await self._request(
            device,
            "POST",
            f"/redfish/v1/Systems/{system_id}/Actions/ComputerSystem.Reset",
            json_body={"ResetType": reset_type},
        )
        return ControlResult(
            ok=True,
            device_id=device.device_id,
            action=f"power_{action}",
            target=system_id,
            previous_state=None,
            new_state=reset_type,
            audit_id="",
            message=f"Redfish ComputerSystem.Reset ({reset_type}) accepted on {system_id}",
        )

    async def set_server_power_state(
        self,
        device: Device,
        action: ServerPowerAction,
    ) -> ControlResult:
        """Alias for `set_power_state` matching the MCP tool surface."""
        return await self.set_power_state(device, action)

    async def set_power_cap(
        self,
        device: Device,
        watts: float,
    ) -> ControlResult:
        if not math.isfinite(watts):
            raise ValueError("Power cap must be a finite positive wattage")
        if watts <= 0.0:
            raise ValueError(f"Power cap must be > 0 Watts, got {watts}")
        if device.max_power_cap_watts is not None and watts > device.max_power_cap_watts:
            raise ValueError(
                f"Requested power cap {watts} W exceeds max_power_cap_watts "
                f"({device.max_power_cap_watts} W) on {device.device_id!r}"
            )

        chassis_id = await self._resolve_chassis_id(device)
        power_path = f"/redfish/v1/Chassis/{chassis_id}/Power"
        get_resp = await self._request(device, "GET", power_path)
        etag = get_resp.headers.get("ETag") or get_resp.headers.get("etag")

        previous_cap: str | None = None
        try:
            payload = get_resp.json()
            if isinstance(payload, dict):
                controls = payload.get("PowerControl")
                if isinstance(controls, list) and controls and isinstance(controls[0], dict):
                    limit = controls[0].get("PowerLimit")
                    if isinstance(limit, dict) and limit.get("LimitInWatts") is not None:
                        previous_cap = str(limit["LimitInWatts"])
        except ValueError:
            pass

        limit_watts = max(1, int(round(watts)))
        patch_headers = {"If-Match": etag} if etag else None
        await self._request(
            device,
            "PATCH",
            power_path,
            json_body={
                "PowerControl": [
                    {
                        "MemberId": "0",
                        "PowerLimit": {"LimitInWatts": limit_watts},
                    }
                ]
            },
            extra_headers=patch_headers,
        )
        return ControlResult(
            ok=True,
            device_id=device.device_id,
            action="set_power_cap",
            target=chassis_id,
            previous_state=previous_cap,
            new_state=str(limit_watts),
            audit_id="",
            message=f"Set Redfish power cap to {limit_watts} W on chassis {chassis_id}",
        )

    async def close(self) -> None:
        for client in self._owned_clients.values():
            await client.aclose()
        self._owned_clients.clear()


__all__ = ["RedfishBmcDriver"]
