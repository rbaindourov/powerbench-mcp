"""Cisco Nexus / Catalyst switch driver (NX-API REST + SNMP + Carbon CO2e)."""

from __future__ import annotations

import re
import time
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
from powerbench_mcp.drivers.carbon import ElectricityMapsClient
from powerbench_mcp.drivers.snmp_client import PySnmpClient, SnmpClient, SnmpConfig
from powerbench_mcp.models import (
    DataQuality,
    Device,
    DeviceAlarm,
    SubComponent,
    TelemetryReading,
    compute_co2e_kg_hr,
)

# RFC 4133 ENTITY-MIB
OID_ENT_PHYSICAL_DESCR = ".1.3.6.1.2.1.47.1.1.1.1.2"
OID_ENT_PHYSICAL_NAME = ".1.3.6.1.2.1.47.1.1.1.1.7"

# CISCO-ENTITY-FRU-CONTROL-MIB
OID_CEFC_POWER_UNITS = ".1.3.6.1.4.1.9.9.117.1.1.1.1.2"
OID_CEFC_FRU_TOTAL_DRAWN_CURRENT = ".1.3.6.1.4.1.9.9.117.1.1.1.1.4"
OID_CEFC_FRU_POWER_ADMIN_STATUS = ".1.3.6.1.4.1.9.9.117.1.1.2.1.1"
OID_CEFC_FRU_POWER_OPER_STATUS = ".1.3.6.1.4.1.9.9.117.1.1.2.1.2"

# CISCO-ENVMON-MIB
OID_CISCO_ENVMON_TEMP_DESCR = ".1.3.6.1.4.1.9.9.13.1.3.1.2"
OID_CISCO_ENVMON_TEMP_VALUE = ".1.3.6.1.4.1.9.9.13.1.3.1.3"

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_VOLTAGE_AT_RE = re.compile(r"@\s*(\d+(?:\.\d+)?)\s*V", re.IGNORECASE)

_CEFC_OPER_STATUS_MAP: dict[int, str] = {
    1: "offEnvOther",
    2: "on",
    3: "offAdmin",
    4: "offDenied",
    5: "offEnvPower",
    6: "offEnvTemp",
    7: "offEnvFan",
    8: "failed",
    9: "onButFanFail",
    10: "offCooling",
    11: "offConnectorRating",
    12: "onButInlinePowerFail",
}


def _parse_numeric(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _NUMBER_RE.search(str(value))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _normalize_rows(obj: Any) -> list[dict[str, Any]]:
    if isinstance(obj, list):
        return [item for item in obj if isinstance(item, dict)]
    if isinstance(obj, dict):
        return [obj]
    return []


def _strip_oid_prefix(oid: str, base_oid: str) -> str:
    norm_oid = oid if oid.startswith(".") else f".{oid}"
    norm_base = base_oid if base_oid.startswith(".") else f".{base_oid}"
    prefix = f"{norm_base}."
    if norm_oid.startswith(prefix):
        return norm_oid[len(prefix) :]
    return norm_oid.rsplit(".", 1)[-1]


def _parse_cefc_power_units(raw: Any, default_voltage: float) -> tuple[float, float]:
    """Parse `cefcPowerUnits` OCTET STRING (e.g., 'CentiAmps @ 12V') into (scale, volts)."""
    if raw is None:
        return 1.0, default_voltage
    text = str(raw).strip()
    lowered = text.lower()
    if "milli" in lowered:
        scale = 1e-3
    elif "centi" in lowered:
        scale = 1e-2
    elif "deci" in lowered:
        scale = 1e-1
    else:
        scale = 1.0

    v_match = _VOLTAGE_AT_RE.search(text)
    volts = float(v_match.group(1)) if v_match else default_voltage
    return scale, volts


class CiscoSwitchDriver(BaseDriver):
    """Driver for Cisco Nexus/Catalyst switches via NX-API REST and SNMP with CO2e enrichment."""

    driver_name: str = "cisco_switch"

    def __init__(
        self,
        snmp_client: SnmpClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        carbon_client: ElectricityMapsClient | None = None,
    ) -> None:
        self._snmp_injected = snmp_client is not None
        self._snmp: SnmpClient = snmp_client or PySnmpClient()
        self._http_client = http_client
        self._owned_clients: dict[bool, httpx.AsyncClient] = {}
        self._carbon: ElectricityMapsClient = carbon_client or ElectricityMapsClient()
        self._owns_carbon = carbon_client is None
        # device_id -> (last_monotonic_sec, last_watts, cumulative_kwh)
        self._energy_state: dict[str, tuple[float, float, float]] = {}

    def _get_client(self, verify_tls: bool, timeout: float) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        client = self._owned_clients.get(verify_tls)
        if client is None:
            client = httpx.AsyncClient(verify=verify_tls, timeout=timeout)
            self._owned_clients[verify_tls] = client
        return client

    def _integrate_kwh(self, device_id: str, watts: float | None) -> float | None:
        if watts is None:
            existing = self._energy_state.get(device_id)
            return existing[2] if existing is not None else None

        now = time.monotonic()
        if device_id in self._energy_state:
            prev_t, prev_w, cum_kwh = self._energy_state[device_id]
            dt_sec = max(0.0, now - prev_t)
            delta_kwh = ((prev_w + watts) / 2.0 / 1000.0) * (dt_sec / 3600.0)
            cum_kwh += delta_kwh
        else:
            cum_kwh = 0.0
        self._energy_state[device_id] = (now, watts, cum_kwh)
        return cum_kwh

    @staticmethod
    def _nxapi_endpoint(device: Device) -> str:
        raw = str(device.metadata.get("nxapi_url") or "").strip().rstrip("/")
        if not raw.startswith(("http://", "https://")):
            raw = f"https://{raw}"
        return raw if raw.endswith("/ins") else f"{raw}/ins"

    def _can_snmp_fallback(self, device: Device) -> bool:
        if not device.host or not device.host.strip():
            return False
        if self._snmp_injected:
            return True
        return any(
            key in device.metadata for key in ("snmp_community", "snmp_v3_user", "snmp_version")
        )

    async def _nxapi_cli_show(self, device: Device, command: str) -> dict[str, Any]:
        url = self._nxapi_endpoint(device)
        verify_tls = bool(device.metadata.get("verify_tls", True))
        timeout = float(device.metadata.get("timeout", 10.0))
        client = self._get_client(verify_tls=verify_tls, timeout=timeout)

        auth: httpx.BasicAuth | None = None
        username = device.metadata.get("username")
        if username is not None and str(username).strip():
            auth = httpx.BasicAuth(str(username), str(device.metadata.get("password") or ""))

        payload = {
            "ins_api": {
                "version": "1.0",
                "type": "cli_show",
                "chunk": "0",
                "sid": "1",
                "input": command,
                "output_format": "json",
            }
        }
        try:
            resp = await client.post(
                url,
                json=payload,
                auth=auth if auth is not None else httpx.USE_CLIENT_DEFAULT,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise DriverTimeoutError(f"NX-API POST {url} ({command}) timed out: {exc}") from exc
        except httpx.RequestError as exc:
            raise DriverConnectionError(
                f"NX-API POST {url} ({command}) connection failed: {exc}"
            ) from exc

        if resp.status_code in (401, 403):
            raise DriverAuthError(f"NX-API authentication failed ({resp.status_code}) on {url}")
        if resp.status_code in (404, 405, 501):
            raise DriverUnsupportedError(
                f"NX-API endpoint unsupported ({resp.status_code}) on {url}"
            )
        if resp.status_code >= 500:
            raise DriverConnectionError(
                f"NX-API server error HTTP {resp.status_code} on {url}: {resp.text[:200]}"
            )
        if resp.status_code >= 400:
            raise DriverError(
                f"NX-API request failed HTTP {resp.status_code} on {url}: {resp.text[:200]}"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise DriverError(f"Invalid JSON from NX-API {url} for {command!r}") from exc

        if not isinstance(data, dict):
            raise DriverError(f"Unexpected NX-API response type from {url}")

        ins_api = data.get("ins_api")
        if not isinstance(ins_api, dict):
            return data
        outputs = ins_api.get("outputs")
        if not isinstance(outputs, dict):
            return {}
        output = outputs.get("output")
        if isinstance(output, list):
            output = output[0] if output else {}
        if not isinstance(output, dict):
            return {}
        code = str(output.get("code") or "200")
        if code not in ("200", "0"):
            msg = output.get("msg") or output.get("clierror") or f"code={code}"
            raise DriverError(f"NX-API CLI error for {command!r} on {url}: {msg}")
        body = output.get("body")
        return body if isinstance(body, dict) else {}

    async def _read_nxapi(
        self,
        device: Device,
    ) -> tuple[
        float | None,
        float | None,
        float | None,
        float | None,
        list[SubComponent],
        list[DeviceAlarm],
        list[str],
    ]:
        power_body = await self._nxapi_cli_show(device, "show environment power")
        notes: list[str] = []
        alarms: list[DeviceAlarm] = []
        subcomponents: list[SubComponent] = []

        powersup = power_body.get("powersup")
        ps_container = powersup if isinstance(powersup, dict) else power_body
        table_ps = ps_container.get("TABLE_psinfo") if isinstance(ps_container, dict) else None
        rows_ps = _normalize_rows(
            table_ps.get("ROW_psinfo") if isinstance(table_ps, dict) else None
        )

        total_out_w = 0.0
        has_out_w = False
        total_in_w = 0.0
        has_in_w = False

        for idx, row in enumerate(rows_ps, start=1):
            ps_id = str(row.get("psnum") or idx)
            ps_model = str(row.get("psmodel") or row.get("model") or f"PSU {ps_id}").strip()
            status_raw = row.get("status") or row.get("ps_status")
            status_str = str(status_raw).strip() if status_raw is not None else None

            out_w = _parse_numeric(row.get("actual_out"))
            if out_w is None:
                out_w = _parse_numeric(row.get("watts"))
            in_w = _parse_numeric(row.get("actual_input"))
            if out_w is None:
                out_w = in_w

            if out_w is not None and out_w >= 0.0:
                total_out_w += out_w
                has_out_w = True
            if in_w is not None and in_w > 0.0:
                total_in_w += in_w
                has_in_w = True

            if status_str and any(
                bad in status_str.lower() for bad in ("fail", "shut", "err", "fault")
            ):
                alarms.append(
                    DeviceAlarm(
                        code="PSU_FAULT",
                        severity="critical",
                        message=f"Cisco switch PSU {ps_id} ({ps_model}) status={status_str}",
                        metric="psu_status",
                    )
                )

            subcomponents.append(
                SubComponent(
                    component_id=f"psu-{ps_id}",
                    component_type="psu",
                    name=ps_model,
                    state=status_str,
                    watts=out_w if out_w is not None and out_w >= 0.0 else None,
                    quality=int(DataQuality.LIVE_DIRECT),
                )
            )

        if not has_out_w and isinstance(ps_container, dict):
            summary = ps_container.get("power_summary")
            if isinstance(summary, dict):
                summary_out = _parse_numeric(summary.get("tot_pow_out_actual_draw"))
                summary_in = _parse_numeric(summary.get("tot_pow_input_actual_draw"))
                if summary_out is not None and summary_out >= 0.0:
                    total_out_w = summary_out
                    has_out_w = True
                if summary_in is not None and summary_in > 0.0:
                    total_in_w = summary_in
                    has_in_w = True

        watts: float | None = total_out_w if has_out_w else None
        power_factor: float | None = None
        if has_out_w and has_in_w and total_in_w > 0.0:
            power_factor = min(1.0, max(0.0, total_out_w / total_in_w))

        temp_c: float | None = None
        try:
            temp_body = await self._nxapi_cli_show(device, "show environment temperature")
        except DriverError as exc:
            notes.append(f"NX-API temperature query skipped: {exc}")
            temp_body = {}

        table_temp = temp_body.get("TABLE_tempinfo") if isinstance(temp_body, dict) else None
        rows_temp = _normalize_rows(
            table_temp.get("ROW_tempinfo") if isinstance(table_temp, dict) else None
        )
        inlet_temps: list[float] = []
        all_temps: list[float] = []
        for idx, row in enumerate(rows_temp, start=1):
            cur_temp = _parse_numeric(row.get("curtemp"))
            if cur_temp is None:
                continue
            sensor_name = str(
                row.get("sensor") or row.get("tempmod") or row.get("module") or f"Sensor {idx}"
            ).strip()
            all_temps.append(cur_temp)
            if "inlet" in sensor_name.lower() or "intake" in sensor_name.lower():
                inlet_temps.append(cur_temp)
            subcomponents.append(
                SubComponent(
                    component_id=f"temp-{idx}",
                    component_type="inlet_sensor",
                    name=sensor_name,
                    temp_c=cur_temp,
                    state=str(row.get("alarmstatus")) if row.get("alarmstatus") else None,
                    quality=int(DataQuality.LIVE_DIRECT),
                )
            )
        if inlet_temps:
            temp_c = max(inlet_temps)
        elif all_temps:
            temp_c = max(all_temps)

        return watts, temp_c, power_factor, None, subcomponents, alarms, notes

    async def _read_snmp(
        self,
        device: Device,
        *,
        quality: int,
    ) -> tuple[
        float | None,
        float | None,
        float | None,
        float | None,
        float | None,
        list[SubComponent],
        list[DeviceAlarm],
        list[str],
        str,
    ]:
        if not device.host or not device.host.strip():
            raise DriverConnectionError(
                f"No host configured for Cisco SNMP device {device.device_id!r}"
            )
        snmp_cfg = SnmpConfig.from_device(device)
        nominal_voltage = float(device.metadata.get("nominal_voltage", 12.0))

        units_walk = await self._snmp.walk(device.host, OID_CEFC_POWER_UNITS, snmp_cfg)
        current_walk = await self._snmp.walk(
            device.host, OID_CEFC_FRU_TOTAL_DRAWN_CURRENT, snmp_cfg
        )
        oper_walk = await self._snmp.walk(device.host, OID_CEFC_FRU_POWER_OPER_STATUS, snmp_cfg)
        name_walk = await self._snmp.walk(device.host, OID_ENT_PHYSICAL_NAME, snmp_cfg)
        descr_walk = await self._snmp.walk(device.host, OID_ENT_PHYSICAL_DESCR, snmp_cfg)
        temp_val_walk = await self._snmp.walk(device.host, OID_CISCO_ENVMON_TEMP_VALUE, snmp_cfg)
        temp_descr_walk = await self._snmp.walk(device.host, OID_CISCO_ENVMON_TEMP_DESCR, snmp_cfg)

        units_by_idx: dict[str, tuple[float, float]] = {}
        for oid, raw_unit in units_walk.items():
            idx = _strip_oid_prefix(oid, OID_CEFC_POWER_UNITS)
            units_by_idx[idx] = _parse_cefc_power_units(raw_unit, nominal_voltage)

        default_unit = next(iter(units_by_idx.values())) if units_by_idx else (1.0, nominal_voltage)

        names_by_idx = {
            _strip_oid_prefix(oid, OID_ENT_PHYSICAL_NAME): str(val)
            for oid, val in name_walk.items()
        }
        descr_by_idx = {
            _strip_oid_prefix(oid, OID_ENT_PHYSICAL_DESCR): str(val)
            for oid, val in descr_walk.items()
        }
        oper_by_idx = {
            _strip_oid_prefix(oid, OID_CEFC_FRU_POWER_OPER_STATUS): val
            for oid, val in oper_walk.items()
        }

        notes: list[str] = []
        alarms: list[DeviceAlarm] = []
        subcomponents: list[SubComponent] = []

        total_watts = 0.0
        total_amps = 0.0
        voltages: list[float] = []
        has_power = False

        for oid, raw_curr in current_walk.items():
            idx = _strip_oid_prefix(oid, OID_CEFC_FRU_TOTAL_DRAWN_CURRENT)
            curr_val = _parse_numeric(raw_curr)
            if curr_val is None or curr_val < 0.0:
                continue
            scale, volts_val = units_by_idx.get(idx, default_unit)
            amps = curr_val * scale
            fru_watts = amps * volts_val

            fru_name = names_by_idx.get(idx) or descr_by_idx.get(idx) or f"FRU {idx}"
            oper_raw = oper_by_idx.get(idx)
            oper_code = int(oper_raw) if isinstance(oper_raw, int) else None
            oper_state = (
                _CEFC_OPER_STATUS_MAP.get(oper_code, str(oper_raw))
                if oper_code is not None
                else None
            )
            if oper_code in (8, 9):
                alarms.append(
                    DeviceAlarm(
                        code="PSU_FAULT",
                        severity="critical",
                        message=f"Cisco FRU {fru_name} (index {idx}) oper_status={oper_state}",
                        metric="fru_oper_status",
                        value=float(oper_code),
                    )
                )

            subcomponents.append(
                SubComponent(
                    component_id=f"fru-{idx}",
                    component_type="psu",
                    name=fru_name,
                    state=oper_state,
                    watts=fru_watts,
                    volts=volts_val,
                    amps=amps,
                    quality=quality,
                )
            )
            total_watts += fru_watts
            total_amps += amps
            voltages.append(volts_val)
            has_power = True

        temp_descr_by_idx = {
            _strip_oid_prefix(oid, OID_CISCO_ENVMON_TEMP_DESCR): str(val)
            for oid, val in temp_descr_walk.items()
        }
        inlet_temps: list[float] = []
        all_temps: list[float] = []
        for oid, raw_temp in temp_val_walk.items():
            idx = _strip_oid_prefix(oid, OID_CISCO_ENVMON_TEMP_VALUE)
            t_val = _parse_numeric(raw_temp)
            if t_val is None:
                continue
            t_name = temp_descr_by_idx.get(idx) or f"EnvMon Temp {idx}"
            all_temps.append(t_val)
            if "inlet" in t_name.lower() or "intake" in t_name.lower():
                inlet_temps.append(t_val)
            subcomponents.append(
                SubComponent(
                    component_id=f"temp-{idx}",
                    component_type="inlet_sensor",
                    name=t_name,
                    temp_c=t_val,
                    quality=quality,
                )
            )

        temp_c: float | None = None
        if inlet_temps:
            temp_c = max(inlet_temps)
        elif all_temps:
            temp_c = max(all_temps)

        watts = total_watts if has_power else None
        amps_out = total_amps if has_power else None
        volts_out = (sum(voltages) / len(voltages)) if voltages else None
        proto = f"snmp_v{snmp_cfg.version}"
        return watts, temp_c, None, volts_out, amps_out, subcomponents, alarms, notes, proto

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        use_nxapi = bool(
            device.metadata.get("nxapi_url") and str(device.metadata.get("nxapi_url")).strip()
        )
        watts: float | None = None
        temp_c: float | None = None
        power_factor: float | None = None
        volts: float | None = None
        amps: float | None = None
        subcomponents: list[SubComponent] = []
        alarms: list[DeviceAlarm] = []
        notes: list[str] = []
        fallback_active = False
        quality_score = int(DataQuality.LIVE_DIRECT)
        protocol_used = "nxapi_rest" if use_nxapi else "snmp_v2c"

        if use_nxapi:
            try:
                (
                    watts,
                    temp_c,
                    power_factor,
                    volts,
                    subcomponents,
                    alarms,
                    notes,
                ) = await self._read_nxapi(device)
            except (DriverTimeoutError, DriverConnectionError) as exc:
                if not self._can_snmp_fallback(device):
                    raise
                fallback_active = True
                quality_score = int(DataQuality.FALLBACK_PROTOCOL)
                (
                    watts,
                    temp_c,
                    power_factor,
                    volts,
                    amps,
                    subcomponents,
                    alarms,
                    snmp_notes,
                    snmp_proto,
                ) = await self._read_snmp(device, quality=quality_score)
                protocol_used = f"{snmp_proto}_fallback"
                notes.append(f"NX-API failed ({exc}); fell back to Cisco SNMP")
                notes.extend(snmp_notes)
        else:
            (
                watts,
                temp_c,
                power_factor,
                volts,
                amps,
                subcomponents,
                alarms,
                notes,
                protocol_used,
            ) = await self._read_snmp(device, quality=quality_score)

        if watts is None and temp_c is None and not subcomponents:
            quality_score = int(DataQuality.UNAVAILABLE)
            notes.append("Cisco switch returned no power or thermal telemetry")

        if power_factor is None and watts is not None:
            raw_pf = device.metadata.get("power_factor")
            if raw_pf is not None:
                power_factor = min(1.0, max(0.0, float(raw_pf)))
            else:
                power_factor = 0.95
                notes.append("power_factor defaulted to nominal 0.95 PSU efficiency")

        kwh = self._integrate_kwh(device.device_id, watts)

        zone_raw = device.metadata.get("electricity_maps_zone") or device.metadata.get(
            "carbon_zone"
        )
        zone = str(zone_raw).strip() if zone_raw is not None and str(zone_raw).strip() else None
        carbon_intensity, carbon_note = await self._carbon.get_carbon_intensity(zone=zone)
        notes.append(carbon_note)
        estimated_co2e = compute_co2e_kg_hr(watts, carbon_intensity)

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            watts=watts,
            kwh=kwh,
            volts=volts,
            amps=amps,
            power_factor=power_factor,
            temp_c=temp_c,
            carbon_intensity_gco2_kwh=carbon_intensity,
            estimated_co2e_kg_hr=estimated_co2e,
            subcomponents=subcomponents,
            quality_score=quality_score,
            protocol_used=protocol_used,
            fallback_active=fallback_active,
            alarms=alarms,
            notes=notes,
        )

    async def close(self) -> None:
        for client in self._owned_clients.values():
            await client.aclose()
        self._owned_clients.clear()
        if self._owns_carbon:
            await self._carbon.close()


__all__ = ["CiscoSwitchDriver"]
