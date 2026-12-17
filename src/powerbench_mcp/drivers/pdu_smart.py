"""Clean-room 3-phase smart PDU driver for Raritan PDU2 and ServerTech Sentry3."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

import httpx

from powerbench_mcp.drivers.base import (
    BaseDriver,
    DriverAuthError,
    DriverConnectionError,
    DriverError,
    DriverTimeoutError,
    DriverUnsupportedError,
)
from powerbench_mcp.drivers.snmp_client import PySnmpClient, SnmpClient, SnmpConfig
from powerbench_mcp.models import (
    ControlResult,
    DataQuality,
    Device,
    DeviceAlarm,
    DiagnosticReport,
    OutletControlAction,
    SubComponent,
    TelemetryReading,
    compute_phase_imbalance_pct,
)

PhaseName = Literal["L1", "L2", "L3"]

# Raritan PDU2-MIB (.1.3.6.1.4.1.13742.6.*)
OID_RARITAN_INLET_SENSOR_DECIMALS = ".1.3.6.1.4.1.13742.6.3.3.4.1.7"
OID_RARITAN_POLE_SENSOR_DECIMALS = ".1.3.6.1.4.1.13742.6.3.3.6.1.7"
OID_RARITAN_OUTLET_SWITCH_OP = ".1.3.6.1.4.1.13742.6.4.1.2.1.2"
OID_RARITAN_OUTLET_SWITCH_STATE = ".1.3.6.1.4.1.13742.6.4.1.2.1.3"
OID_RARITAN_INLET_SENSOR_AVAIL = ".1.3.6.1.4.1.13742.6.5.2.3.1.3"
OID_RARITAN_INLET_SENSOR_VALUE = ".1.3.6.1.4.1.13742.6.5.2.3.1.4"
OID_RARITAN_POLE_SENSOR_AVAIL = ".1.3.6.1.4.1.13742.6.5.2.4.1.3"
OID_RARITAN_POLE_SENSOR_VALUE = ".1.3.6.1.4.1.13742.6.5.2.4.1.4"

# PDU2-MIB SensorTypeEnumeration
_RARITAN_SENSOR_RMS_CURRENT = 1
_RARITAN_SENSOR_RMS_VOLTAGE = 4
_RARITAN_SENSOR_ACTIVE_POWER = 5
_RARITAN_SENSOR_APPARENT_POWER = 6
_RARITAN_SENSOR_POWER_FACTOR = 7
_RARITAN_SENSOR_ACTIVE_ENERGY = 8
_RARITAN_SENSOR_FREQUENCY = 23

_RARITAN_DEFAULT_DECIMALS: dict[int, int] = {
    _RARITAN_SENSOR_RMS_CURRENT: 2,  # 0.01 A
    _RARITAN_SENSOR_RMS_VOLTAGE: 1,  # 0.1 V
    _RARITAN_SENSOR_ACTIVE_POWER: 0,  # 1 W
    _RARITAN_SENSOR_APPARENT_POWER: 0,  # 1 VA
    _RARITAN_SENSOR_POWER_FACTOR: 2,  # 0.01
    _RARITAN_SENSOR_ACTIVE_ENERGY: 0,  # 1 Wh
    _RARITAN_SENSOR_FREQUENCY: 1,  # 0.1 Hz
}

_RARITAN_JSONRPC_PSTATE: dict[OutletControlAction, int] = {
    "off": 0,
    "on": 1,
    "cycle": 2,
}

_RARITAN_SNMP_SWITCH_OP: dict[OutletControlAction, int] = {
    "off": 0,
    "on": 1,
    "cycle": 2,
}

_RARITAN_SNMP_STATE_MAP: dict[int, Literal["on", "off", "unknown"]] = {
    7: "on",
    8: "off",
}

# ServerTech Sentry3-MIB (.1.3.6.1.4.1.1718.3.*)
OID_SENTRY3_SYSTEM_TOTAL_POWER = ".1.3.6.1.4.1.1718.3.1.6.0"
OID_SENTRY3_INFEED_TABLE = ".1.3.6.1.4.1.1718.3.2.2.1"
OID_SENTRY3_OUTLET_STATUS = ".1.3.6.1.4.1.1718.3.2.3.1.5"
OID_SENTRY3_OUTLET_CONTROL = ".1.3.6.1.4.1.1718.3.2.3.1.11"
OID_SENTRY3_TEMP_VALUE = ".1.3.6.1.4.1.1718.3.2.5.1.6"
OID_SENTRY3_HUMID_VALUE = ".1.3.6.1.4.1.1718.3.2.5.1.10"

_SENTRY3_CONTROL_MAP: dict[OutletControlAction, int] = {
    "on": 1,
    "off": 2,
    "cycle": 3,
}

_SENTRY3_OUTLET_STATUS_MAP: dict[int, Literal["on", "off", "unknown"]] = {
    0: "off",
    1: "on",
    2: "off",
    3: "on",
}

_POLE_TO_PHASE: dict[int, PhaseName] = {
    1: "L1",
    2: "L2",
    3: "L3",
}

_DEFAULT_PHASE_AMPS_THRESHOLD = 24.0
_DEFAULT_PHASE_IMBALANCE_THRESHOLD_PCT = 25.0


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


def _validate_outlet_id(outlet_id: str) -> int:
    try:
        num = int(str(outlet_id).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid outlet_id {outlet_id!r}: must be a 1-based integer") from exc
    if num < 1:
        raise ValueError(f"Invalid outlet_id {outlet_id!r}: must be >= 1 (1-based indexing)")
    return num


def _parse_suffix_ints(oid: str, prefix: str) -> tuple[int, ...] | None:
    norm_oid = oid.lstrip(".")
    norm_prefix = prefix.lstrip(".")
    if not norm_oid.startswith(norm_prefix + "."):
        return None
    tail = norm_oid[len(norm_prefix) + 1 :]
    if not tail:
        return None
    parts: list[int] = []
    for part in tail.split("."):
        try:
            parts.append(int(part))
        except ValueError:
            return None
    return tuple(parts)


def _extract_raritan_value(container: Any, *keys: str) -> float | None:
    if not isinstance(container, dict):
        return None
    for key in keys:
        if key not in container:
            continue
        raw = container[key]
        if isinstance(raw, dict):
            status = raw.get("status")
            if isinstance(status, dict) and status.get("valid") is False:
                continue
            val = _to_float(raw.get("value"))
            if val is not None:
                return val
        else:
            val = _to_float(raw)
            if val is not None:
                return val
    return None


def _unwrap_jsonrpc(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DriverError("Unexpected non-object JSON-RPC response from Raritan PDU")
    if payload.get("error"):
        err = payload["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise DriverError(f"Raritan JSON-RPC error: {msg}")
    result = payload.get("result", payload)
    if isinstance(result, dict):
        inner = result.get("_ret_")
        if isinstance(inner, dict):
            return {str(k): v for k, v in inner.items()}
        return {str(k): v for k, v in result.items()}
    return {}


def _build_phase_alarms(
    phases: dict[PhaseName, SubComponent],
    device: Device,
) -> list[DeviceAlarm]:
    alarms: list[DeviceAlarm] = []
    amps_threshold = float(
        device.metadata.get("phase_amps_threshold", _DEFAULT_PHASE_AMPS_THRESHOLD)
    )
    imbalance_threshold = float(
        device.metadata.get("phase_imbalance_threshold_pct", _DEFAULT_PHASE_IMBALANCE_THRESHOLD_PCT)
    )

    populated_amps: dict[str, float] = {}
    for phase_name in ("L1", "L2", "L3"):
        sc = phases.get(phase_name)
        if sc is None or sc.amps is None:
            continue
        populated_amps[phase_name] = sc.amps
        if sc.amps > amps_threshold:
            alarms.append(
                DeviceAlarm(
                    code=f"PHASE_OVERLOAD_{phase_name}",
                    severity="critical",
                    message=(
                        f"Phase {phase_name} current {sc.amps:.2f} A "
                        f"exceeds {amps_threshold:.1f} A threshold"
                    ),
                    metric=f"phase_{phase_name}_amps",
                    value=sc.amps,
                    threshold=amps_threshold,
                )
            )

    if len(populated_amps) >= 2:
        imbalance_pct = compute_phase_imbalance_pct(populated_amps)
        if imbalance_pct > imbalance_threshold:
            alarms.append(
                DeviceAlarm(
                    code="PHASE_IMBALANCE",
                    severity="warning",
                    message=(
                        f"3-phase current imbalance {imbalance_pct:.1f}% "
                        f"exceeds {imbalance_threshold:.1f}% threshold"
                    ),
                    metric="phase_imbalance_pct",
                    value=round(imbalance_pct, 2),
                    threshold=imbalance_threshold,
                )
            )

    return alarms


class SmartPduDriver(BaseDriver):
    """3-phase Smart PDU driver for Raritan PDU2 and ServerTech Sentry3."""

    driver_name: str = "pdu_smart"

    def __init__(
        self,
        snmp_client: SnmpClient | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._snmp: SnmpClient = snmp_client if snmp_client is not None else PySnmpClient()
        self._http: httpx.AsyncClient | None = http_client
        self._owned_clients: dict[bool, httpx.AsyncClient] = {}

    async def close(self) -> None:
        """Close internally-owned HTTP clients while leaving injected clients open."""
        for client in self._owned_clients.values():
            await client.aclose()
        self._owned_clients.clear()

    def _get_http_client(self, device: Device) -> httpx.AsyncClient:
        if self._http is not None:
            return self._http
        verify_tls = bool(device.metadata.get("verify_tls", True))
        client = self._owned_clients.get(verify_tls)
        if client is None:
            client = httpx.AsyncClient(verify=verify_tls)
            self._owned_clients[verify_tls] = client
        return client

    @staticmethod
    def _resolve_vendor(device: Device) -> str:
        raw_vendor = device.metadata.get("vendor") or device.vendor
        if raw_vendor:
            vendor = str(raw_vendor).strip().lower()
        else:
            vendor = "raritan" if device.metadata.get("rest_url") else "servertech"
        if vendor not in ("raritan", "servertech"):
            raise DriverUnsupportedError(
                f"Unsupported PDU vendor {vendor!r} on device {device.device_id!r}"
            )
        return vendor

    @staticmethod
    def _has_snmp_configured(device: Device) -> bool:
        return bool(device.host) and (
            device.metadata.get("snmp_community") is not None
            or device.metadata.get("snmp_v3_user") is not None
        )

    @staticmethod
    def _raritan_auth(device: Device) -> tuple[str, str] | None:
        username = device.metadata.get("username")
        if username is None:
            return None
        password = str(device.metadata.get("password") or "")
        return (str(username), password)

    async def _raritan_jsonrpc(
        self,
        device: Device,
        endpoint: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base_url = str(device.metadata.get("rest_url") or "").rstrip("/")
        if not base_url:
            if not device.host:
                raise DriverConnectionError(
                    f"Raritan PDU {device.device_id!r} missing rest_url and host"
                )
            base_url = f"https://{device.host}"

        url = f"{base_url}{endpoint}"
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params

        timeout = float(device.metadata.get("rest_timeout", 5.0))
        client = self._get_http_client(device)
        auth = self._raritan_auth(device)
        if auth is not None:
            response = await client.post(url, json=body, auth=auth, timeout=timeout)
        else:
            response = await client.post(url, json=body, timeout=timeout)
        if response.status_code in (401, 403):
            raise DriverAuthError(
                f"Raritan JSON-RPC auth failed on {device.device_id!r} "
                f"(HTTP {response.status_code})"
            )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise DriverError(
                f"Malformed JSON response from Raritan PDU {device.device_id!r}: {exc}"
            ) from exc
        return _unwrap_jsonrpc(payload)

    async def _read_raritan_rest(self, device: Device) -> TelemetryReading:
        pdu_meta: dict[str, Any] = {}
        try:
            pdu_meta = await self._raritan_jsonrpc(device, "/model/pdu/0", "getMetaData")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                raise
            if exc.response.status_code != 404:
                raise DriverError(
                    f"Raritan /model/pdu/0 returned HTTP {exc.response.status_code}"
                ) from exc

        inlet_readings = await self._raritan_jsonrpc(device, "/model/inlet/0", "getReadings")
        quality = int(DataQuality.LIVE_DIRECT)

        watts = _extract_raritan_value(inlet_readings, "activePower", "watts")
        va = _extract_raritan_value(inlet_readings, "apparentPower", "va")
        amps = _extract_raritan_value(inlet_readings, "rmsCurrent", "amps")
        volts = _extract_raritan_value(inlet_readings, "rmsVoltage", "volts")
        power_factor = _extract_raritan_value(inlet_readings, "powerFactor", "power_factor")
        frequency_hz = _extract_raritan_value(inlet_readings, "lineFrequency", "frequency_hz")
        active_energy_wh = _extract_raritan_value(inlet_readings, "activeEnergy", "energy_wh")
        kwh = _extract_raritan_value(inlet_readings, "kwh", "activeEnergyKwh")
        if kwh is None and active_energy_wh is not None and active_energy_wh >= 0.0:
            kwh = active_energy_wh / 1000.0

        temp_c = _extract_raritan_value(inlet_readings, "temperature", "temp_c")
        if temp_c is None:
            temp_c = _extract_raritan_value(pdu_meta, "temperature", "temp_c")
        humidity_pct = _extract_raritan_value(inlet_readings, "humidity", "humidity_pct")
        if humidity_pct is None:
            humidity_pct = _extract_raritan_value(pdu_meta, "humidity", "humidity_pct")

        phases: dict[PhaseName, SubComponent] = {}
        raw_poles = inlet_readings.get("poles")
        if isinstance(raw_poles, list):
            for idx, pole_data in enumerate(raw_poles[:3], start=1):
                phase_name = _POLE_TO_PHASE[idx]
                if isinstance(pole_data, dict):
                    p_watts = _extract_raritan_value(pole_data, "activePower", "watts")
                    p_va = _extract_raritan_value(pole_data, "apparentPower", "va")
                    p_volts = _extract_raritan_value(pole_data, "rmsVoltage", "volts")
                    p_amps = _extract_raritan_value(pole_data, "rmsCurrent", "amps")
                    p_pf = _extract_raritan_value(pole_data, "powerFactor", "power_factor")
                    if p_pf is not None:
                        p_pf = min(1.0, max(0.0, p_pf))
                    phases[phase_name] = SubComponent(
                        component_id=f"{device.device_id}-{phase_name}",
                        component_type="phase",
                        name=f"Phase {phase_name}",
                        phase=phase_name,
                        watts=p_watts,
                        va=p_va,
                        volts=p_volts,
                        amps=p_amps,
                        power_factor=p_pf,
                        quality=quality,
                    )
        elif isinstance(raw_poles, dict):
            zero_based = "0" in raw_poles or 0 in raw_poles
            for key, pole_data in raw_poles.items():
                mapped_phase = self._map_pole_key(key, zero_based=zero_based)
                if mapped_phase is not None and isinstance(pole_data, dict):
                    p_pf = _extract_raritan_value(pole_data, "powerFactor", "power_factor")
                    if p_pf is not None:
                        p_pf = min(1.0, max(0.0, p_pf))
                    phases[mapped_phase] = SubComponent(
                        component_id=f"{device.device_id}-{mapped_phase}",
                        component_type="phase",
                        name=f"Phase {mapped_phase}",
                        phase=mapped_phase,
                        watts=_extract_raritan_value(pole_data, "activePower", "watts"),
                        va=_extract_raritan_value(pole_data, "apparentPower", "va"),
                        volts=_extract_raritan_value(pole_data, "rmsVoltage", "volts"),
                        amps=_extract_raritan_value(pole_data, "rmsCurrent", "amps"),
                        power_factor=p_pf,
                        quality=quality,
                    )

        if not phases:
            for idx in range(3):
                try:
                    pole_data = await self._raritan_jsonrpc(
                        device, f"/model/inlet/0/poles/{idx}", "getReadings"
                    )
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        break
                    raise
                phase_name = _POLE_TO_PHASE[idx + 1]
                p_watts = _extract_raritan_value(pole_data, "activePower", "watts")
                p_va = _extract_raritan_value(pole_data, "apparentPower", "va")
                p_volts = _extract_raritan_value(pole_data, "rmsVoltage", "volts")
                p_amps = _extract_raritan_value(pole_data, "rmsCurrent", "amps")
                p_pf = _extract_raritan_value(pole_data, "powerFactor", "power_factor")
                if p_pf is not None:
                    p_pf = min(1.0, max(0.0, p_pf))
                if any(v is not None for v in (p_watts, p_va, p_volts, p_amps, p_pf)):
                    phases[phase_name] = SubComponent(
                        component_id=f"{device.device_id}-{phase_name}",
                        component_type="phase",
                        name=f"Phase {phase_name}",
                        phase=phase_name,
                        watts=p_watts,
                        va=p_va,
                        volts=p_volts,
                        amps=p_amps,
                        power_factor=p_pf,
                        quality=quality,
                    )

        subcomponents: list[SubComponent] = []
        if temp_c is not None or watts is not None or volts is not None or amps is not None:
            subcomponents.append(
                SubComponent(
                    component_id=f"{device.device_id}-inlet-1",
                    component_type="inlet_sensor",
                    name="Inlet 1",
                    watts=watts,
                    va=va,
                    volts=volts,
                    amps=amps,
                    power_factor=min(1.0, max(0.0, power_factor))
                    if power_factor is not None
                    else None,
                    temp_c=temp_c,
                    quality=quality,
                )
            )

        raw_outlets = pdu_meta.get("outlets")
        if isinstance(raw_outlets, list):
            for idx, outlet_info in enumerate(raw_outlets, start=1):
                if isinstance(outlet_info, dict):
                    raw_state = str(outlet_info.get("powerState", "unknown")).lower()
                    obs_state: Literal["on", "off", "unknown"] = (
                        "on"
                        if raw_state in ("on", "1", "true")
                        else "off"
                        if raw_state in ("off", "0", "false")
                        else "unknown"
                    )
                    subcomponents.append(
                        SubComponent(
                            component_id=f"{device.device_id}-outlet-{idx}",
                            component_type="outlet",
                            name=str(outlet_info.get("name") or f"Outlet {idx}"),
                            outlet_number=idx,
                            state=obs_state,
                            watts=_extract_raritan_value(outlet_info, "activePower", "watts"),
                            amps=_extract_raritan_value(outlet_info, "rmsCurrent", "amps"),
                            volts=_extract_raritan_value(outlet_info, "rmsVoltage", "volts"),
                            quality=quality,
                        )
                    )

        if power_factor is not None:
            power_factor = min(1.0, max(0.0, power_factor))

        alarms = _build_phase_alarms(phases, device)

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            timestamp_utc=datetime.now(UTC),
            watts=watts,
            va=va,
            kwh=kwh,
            volts=volts,
            amps=amps,
            power_factor=power_factor,
            frequency_hz=frequency_hz,
            temp_c=temp_c,
            humidity_pct=humidity_pct,
            phases=phases,
            subcomponents=subcomponents,
            quality_score=quality,
            protocol_used="raritan_jsonrpc",
            fallback_active=False,
            alarms=alarms,
        )

    @staticmethod
    def _map_pole_key(key: Any, *, zero_based: bool = False) -> PhaseName | None:
        s = str(key).strip().upper()
        if s == "L1":
            return "L1"
        if s == "L2":
            return "L2"
        if s == "L3":
            return "L3"
        zero_map: dict[str, PhaseName] = {"0": "L1", "1": "L2", "2": "L3"}
        one_map: dict[str, PhaseName] = {"1": "L1", "2": "L2", "3": "L3"}
        return zero_map.get(s) if zero_based else one_map.get(s)

    async def _read_raritan_snmp(
        self,
        device: Device,
        *,
        is_fallback: bool,
    ) -> TelemetryReading:
        if not device.host:
            raise DriverConnectionError(f"PDU device {device.device_id!r} has no host configured")

        config = SnmpConfig.from_device(device)
        pdu_id = int(device.metadata.get("pdu_id", 1))
        inlet_id = int(device.metadata.get("inlet_id", 1))

        inlet_val_prefix = f"{OID_RARITAN_INLET_SENSOR_VALUE}.{pdu_id}.{inlet_id}"
        inlet_avail_prefix = f"{OID_RARITAN_INLET_SENSOR_AVAIL}.{pdu_id}.{inlet_id}"
        inlet_dec_prefix = f"{OID_RARITAN_INLET_SENSOR_DECIMALS}.{pdu_id}.{inlet_id}"
        pole_avail_prefix = f"{OID_RARITAN_POLE_SENSOR_AVAIL}.{pdu_id}.{inlet_id}"
        pole_val_prefix = f"{OID_RARITAN_POLE_SENSOR_VALUE}.{pdu_id}.{inlet_id}"
        pole_dec_prefix = f"{OID_RARITAN_POLE_SENSOR_DECIMALS}.{pdu_id}.{inlet_id}"
        outlet_state_prefix = f"{OID_RARITAN_OUTLET_SWITCH_STATE}.{pdu_id}"

        inlet_vals_raw = await self._snmp.walk(device.host, inlet_val_prefix, config)
        inlet_avail_raw = await self._snmp.walk(device.host, inlet_avail_prefix, config)
        inlet_dec_raw = await self._snmp.walk(device.host, inlet_dec_prefix, config)
        pole_avail_raw = await self._snmp.walk(device.host, pole_avail_prefix, config)
        pole_vals_raw = await self._snmp.walk(device.host, pole_val_prefix, config)
        pole_dec_raw = await self._snmp.walk(device.host, pole_dec_prefix, config)
        outlet_states_raw = await self._snmp.walk(device.host, outlet_state_prefix, config)

        inlet_avail: dict[int, int] = {}
        for oid, val in inlet_avail_raw.items():
            suffix = _parse_suffix_ints(oid, inlet_avail_prefix)
            if suffix and len(suffix) == 1:
                iv = _to_int(val)
                if iv is not None:
                    inlet_avail[suffix[0]] = iv

        inlet_decimals: dict[int, int] = dict(_RARITAN_DEFAULT_DECIMALS)
        for oid, val in inlet_dec_raw.items():
            suffix = _parse_suffix_ints(oid, inlet_dec_prefix)
            if suffix and len(suffix) == 1:
                iv = _to_int(val)
                if iv is not None and iv >= 0:
                    inlet_decimals[suffix[0]] = iv

        inlet_sensors: dict[int, float] = {}
        for oid, val in inlet_vals_raw.items():
            suffix = _parse_suffix_ints(oid, inlet_val_prefix)
            if suffix and len(suffix) == 1:
                sensor_type = suffix[0]
                if inlet_avail.get(sensor_type, 1) != 1:
                    continue
                num = _to_float(val)
                if num is not None:
                    dec = inlet_decimals.get(sensor_type, 0)
                    inlet_sensors[sensor_type] = num * (10.0 ** (-dec))

        pole_avail: dict[tuple[int, int], int] = {}
        for oid, val in pole_avail_raw.items():
            suffix = _parse_suffix_ints(oid, pole_avail_prefix)
            if suffix and len(suffix) == 2:
                iv = _to_int(val)
                if iv is not None:
                    pole_avail[(suffix[0], suffix[1])] = iv

        pole_decimals: dict[tuple[int, int], int] = {}
        for oid, val in pole_dec_raw.items():
            suffix = _parse_suffix_ints(oid, pole_dec_prefix)
            if suffix and len(suffix) == 2:
                iv = _to_int(val)
                if iv is not None and iv >= 0:
                    pole_decimals[(suffix[0], suffix[1])] = iv

        pole_metrics: dict[int, dict[int, float]] = {}
        for oid, val in pole_vals_raw.items():
            suffix = _parse_suffix_ints(oid, pole_val_prefix)
            if suffix and len(suffix) == 2:
                pole_id, sensor_type = suffix
                if pole_avail.get((pole_id, sensor_type), 1) != 1:
                    continue
                num = _to_float(val)
                if num is not None:
                    dec = pole_decimals.get(
                        (pole_id, sensor_type),
                        _RARITAN_DEFAULT_DECIMALS.get(sensor_type, 0),
                    )
                    pole_metrics.setdefault(pole_id, {})[sensor_type] = num * (10.0 ** (-dec))

        has_any = bool(inlet_sensors or pole_metrics or outlet_states_raw)
        if not has_any:
            quality = int(DataQuality.UNAVAILABLE)
        elif is_fallback:
            quality = int(DataQuality.FALLBACK_PROTOCOL)
        else:
            quality = int(DataQuality.LIVE_DIRECT)

        phases: dict[PhaseName, SubComponent] = {}
        for pole_id, metrics in sorted(pole_metrics.items()):
            phase_name = _POLE_TO_PHASE.get(pole_id)
            if phase_name is None:
                continue
            p_pf = metrics.get(_RARITAN_SENSOR_POWER_FACTOR)
            if p_pf is not None:
                p_pf = min(1.0, max(0.0, p_pf))
            phases[phase_name] = SubComponent(
                component_id=f"{device.device_id}-{phase_name}",
                component_type="phase",
                name=f"Phase {phase_name}",
                phase=phase_name,
                watts=metrics.get(_RARITAN_SENSOR_ACTIVE_POWER),
                va=metrics.get(_RARITAN_SENSOR_APPARENT_POWER),
                volts=metrics.get(_RARITAN_SENSOR_RMS_VOLTAGE),
                amps=metrics.get(_RARITAN_SENSOR_RMS_CURRENT),
                power_factor=p_pf,
                quality=quality,
            )

        watts = inlet_sensors.get(_RARITAN_SENSOR_ACTIVE_POWER)
        va = inlet_sensors.get(_RARITAN_SENSOR_APPARENT_POWER)
        amps = inlet_sensors.get(_RARITAN_SENSOR_RMS_CURRENT)
        volts = inlet_sensors.get(_RARITAN_SENSOR_RMS_VOLTAGE)
        pf = inlet_sensors.get(_RARITAN_SENSOR_POWER_FACTOR)
        freq = inlet_sensors.get(_RARITAN_SENSOR_FREQUENCY)
        energy_wh = inlet_sensors.get(_RARITAN_SENSOR_ACTIVE_ENERGY)
        kwh = energy_wh / 1000.0 if energy_wh is not None and energy_wh >= 0.0 else None

        if watts is None and phases:
            phase_watts = [sc.watts for sc in phases.values() if sc.watts is not None]
            if phase_watts:
                watts = sum(phase_watts)
        if va is None and phases:
            phase_va = [sc.va for sc in phases.values() if sc.va is not None]
            if phase_va:
                va = sum(phase_va)
        if amps is None and phases:
            phase_amps = [sc.amps for sc in phases.values() if sc.amps is not None]
            if phase_amps:
                amps = sum(phase_amps)
        if volts is None and phases:
            phase_volts = [sc.volts for sc in phases.values() if sc.volts is not None]
            if phase_volts:
                volts = sum(phase_volts) / len(phase_volts)

        if pf is not None:
            pf = min(1.0, max(0.0, pf))
        elif watts is not None and va is not None and va > 0.0:
            pf = min(1.0, max(0.0, watts / va))

        subcomponents: list[SubComponent] = []
        if inlet_sensors:
            subcomponents.append(
                SubComponent(
                    component_id=f"{device.device_id}-inlet-{inlet_id}",
                    component_type="inlet_sensor",
                    name=f"Inlet {inlet_id}",
                    watts=watts,
                    va=va,
                    volts=volts,
                    amps=amps,
                    power_factor=pf,
                    quality=quality,
                )
            )

        for oid, val in sorted(outlet_states_raw.items()):
            suffix = _parse_suffix_ints(oid, outlet_state_prefix)
            if suffix and len(suffix) == 1 and suffix[0] >= 1:
                outlet_num = suffix[0]
                state_code = _to_int(val)
                obs_state = (
                    _RARITAN_SNMP_STATE_MAP.get(state_code, "unknown")
                    if state_code is not None
                    else "unknown"
                )
                subcomponents.append(
                    SubComponent(
                        component_id=f"{device.device_id}-outlet-{outlet_num}",
                        component_type="outlet",
                        name=f"Outlet {outlet_num}",
                        outlet_number=outlet_num,
                        state=obs_state,
                        quality=quality,
                    )
                )

        base_proto = "snmp_v3" if config.version == "3" else "snmp_v2c"
        protocol_used = f"{base_proto}_fallback" if is_fallback else base_proto
        notes = ["Primary JSON-RPC failed; fell back to PDU2-MIB SNMP"] if is_fallback else []

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            timestamp_utc=datetime.now(UTC),
            watts=watts,
            va=va,
            kwh=kwh,
            volts=volts,
            amps=amps,
            power_factor=pf,
            frequency_hz=freq,
            phases=phases,
            subcomponents=subcomponents,
            quality_score=quality,
            protocol_used=protocol_used,
            fallback_active=is_fallback,
            alarms=_build_phase_alarms(phases, device),
            notes=notes,
        )

    async def _read_servertech(self, device: Device) -> TelemetryReading:
        if not device.host:
            raise DriverConnectionError(
                f"ServerTech PDU {device.device_id!r} has no host configured"
            )

        config = SnmpConfig.from_device(device)
        tower_id = int(device.metadata.get("tower_id", 1))
        protocol_used = "snmp_v3" if config.version == "3" else "snmp_v2c"

        sys_total_raw = await self._snmp.get(device.host, OID_SENTRY3_SYSTEM_TOTAL_POWER, config)
        infeed_raw = await self._snmp.walk(device.host, OID_SENTRY3_INFEED_TABLE, config)
        temp_raw = await self._snmp.walk(device.host, OID_SENTRY3_TEMP_VALUE, config)
        humid_raw = await self._snmp.walk(device.host, OID_SENTRY3_HUMID_VALUE, config)
        outlet_status_raw = await self._snmp.walk(device.host, OID_SENTRY3_OUTLET_STATUS, config)

        # Parse infeedTable columns: .1.3.6.1.4.1.1718.3.2.2.1.<col>.<tower>.<infeed>
        infeeds_by_tower: dict[tuple[int, int], dict[int, float]] = {}
        for oid, val in infeed_raw.items():
            suffix = _parse_suffix_ints(oid, OID_SENTRY3_INFEED_TABLE)
            if not suffix:
                continue
            col = suffix[0]
            if len(suffix) == 3:
                t_id, infeed_idx = suffix[1], suffix[2]
            elif len(suffix) == 2:
                t_id, infeed_idx = tower_id, suffix[1]
            else:
                continue
            num = _to_float(val)
            if num is None or num < 0.0:
                continue
            infeeds_by_tower.setdefault((t_id, infeed_idx), {})[col] = num

        # Prefer configured tower_id; fallback to all entries if configured tower has none.
        matching_infeeds = {
            idx: cols for (t_id, idx), cols in infeeds_by_tower.items() if t_id == tower_id
        }
        if not matching_infeeds:
            matching_infeeds = {idx: cols for (_, idx), cols in infeeds_by_tower.items()}

        has_any = bool(
            sys_total_raw is not None
            or matching_infeeds
            or temp_raw
            or humid_raw
            or outlet_status_raw
        )
        quality = int(DataQuality.LIVE_DIRECT) if has_any else int(DataQuality.UNAVAILABLE)

        phases: dict[PhaseName, SubComponent] = {}
        total_kwh_parts: list[float] = []
        for infeed_idx, cols in sorted(matching_infeeds.items()):
            amps_val = cols[7] / 100.0 if 7 in cols else None
            volts_val = cols[11] / 10.0 if 11 in cols else None
            watts_val = cols.get(12)
            va_val = cols.get(13)
            pf_val = min(1.0, max(0.0, cols[14] / 100.0)) if 14 in cols else None
            if 15 in cols:
                total_kwh_parts.append(cols[15] / 10.0)

            phase_name = _POLE_TO_PHASE.get(infeed_idx)
            if phase_name is not None:
                phases[phase_name] = SubComponent(
                    component_id=f"{device.device_id}-{phase_name}",
                    component_type="phase",
                    name=f"Phase {phase_name}",
                    phase=phase_name,
                    watts=watts_val,
                    va=va_val,
                    volts=volts_val,
                    amps=amps_val,
                    power_factor=pf_val,
                    quality=quality,
                )

        watts = _to_float(sys_total_raw)
        if watts is not None and watts < 0.0:
            watts = None
        if watts is None and phases:
            phase_watts = [sc.watts for sc in phases.values() if sc.watts is not None]
            if phase_watts:
                watts = sum(phase_watts)

        va: float | None = None
        if phases:
            phase_va = [sc.va for sc in phases.values() if sc.va is not None]
            if phase_va:
                va = sum(phase_va)

        amps: float | None = None
        if phases:
            phase_amps = [sc.amps for sc in phases.values() if sc.amps is not None]
            if phase_amps:
                amps = sum(phase_amps)

        volts: float | None = None
        if phases:
            phase_volts = [sc.volts for sc in phases.values() if sc.volts is not None]
            if phase_volts:
                volts = sum(phase_volts) / len(phase_volts)

        kwh = sum(total_kwh_parts) if total_kwh_parts else None

        power_factor: float | None = None
        if watts is not None and va is not None and va > 0.0:
            power_factor = min(1.0, max(0.0, watts / va))
        elif phases:
            phase_pfs = [sc.power_factor for sc in phases.values() if sc.power_factor is not None]
            if phase_pfs:
                power_factor = min(1.0, max(0.0, sum(phase_pfs) / len(phase_pfs)))

        temps: list[float] = []
        for val in temp_raw.values():
            raw_t = _to_float(val)
            if raw_t is not None and raw_t >= -400.0:
                temps.append(raw_t / 10.0)
        temp_c = max(temps) if temps else None

        humids: list[float] = []
        for val in humid_raw.values():
            raw_h = _to_float(val)
            if raw_h is not None and 0.0 <= raw_h <= 100.0:
                humids.append(raw_h)
        humidity_pct = humids[0] if humids else None

        subcomponents: list[SubComponent] = []
        if temp_c is not None or humidity_pct is not None:
            subcomponents.append(
                SubComponent(
                    component_id=f"{device.device_id}-env-1",
                    component_type="inlet_sensor",
                    name="Environmental Sensor 1",
                    temp_c=temp_c,
                    quality=quality,
                )
            )

        for oid, val in sorted(outlet_status_raw.items()):
            suffix = _parse_suffix_ints(oid, OID_SENTRY3_OUTLET_STATUS)
            if not suffix:
                continue
            outlet_num = suffix[-1]
            if outlet_num < 1:
                continue
            if len(suffix) >= 3 and suffix[0] != tower_id:
                continue
            status_code = _to_int(val)
            obs_state = (
                _SENTRY3_OUTLET_STATUS_MAP.get(status_code, "unknown")
                if status_code is not None
                else "unknown"
            )
            subcomponents.append(
                SubComponent(
                    component_id=f"{device.device_id}-outlet-{outlet_num}",
                    component_type="outlet",
                    name=f"Outlet {outlet_num}",
                    outlet_number=outlet_num,
                    state=obs_state,
                    quality=quality,
                )
            )

        return TelemetryReading(
            device_id=device.device_id,
            site_id=device.site_id,
            rack_id=device.rack_id,
            device_type=device.device_type,
            power_role=device.power_role,
            timestamp_utc=datetime.now(UTC),
            watts=watts,
            va=va,
            kwh=kwh,
            volts=volts,
            amps=amps,
            power_factor=power_factor,
            temp_c=temp_c,
            humidity_pct=humidity_pct,
            phases=phases,
            subcomponents=subcomponents,
            quality_score=quality,
            protocol_used=protocol_used,
            fallback_active=False,
            alarms=_build_phase_alarms(phases, device),
        )

    async def read_telemetry(self, device: Device) -> TelemetryReading:
        """Read normalized 3-phase PDU telemetry from Raritan PDU2 or ServerTech Sentry3."""
        vendor = self._resolve_vendor(device)
        if vendor == "servertech":
            return await self._read_servertech(device)

        has_rest = bool(device.metadata.get("rest_url"))
        if not has_rest:
            return await self._read_raritan_snmp(device, is_fallback=False)

        try:
            return await self._read_raritan_rest(device)
        except httpx.TimeoutException as exc:
            if self._has_snmp_configured(device):
                return await self._read_raritan_snmp(device, is_fallback=True)
            raise DriverTimeoutError(
                f"Raritan JSON-RPC timed out for {device.device_id!r}: {exc}"
            ) from exc
        except httpx.ConnectError as exc:
            if self._has_snmp_configured(device):
                return await self._read_raritan_snmp(device, is_fallback=True)
            raise DriverConnectionError(
                f"Raritan JSON-RPC connection error for {device.device_id!r}: {exc}"
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status >= 500 and self._has_snmp_configured(device):
                return await self._read_raritan_snmp(device, is_fallback=True)
            if status in (401, 403):
                raise DriverAuthError(
                    f"Raritan JSON-RPC auth failed for {device.device_id!r} (HTTP {status})"
                ) from exc
            raise DriverConnectionError(
                f"Raritan JSON-RPC HTTP {status} for {device.device_id!r}"
            ) from exc
        except httpx.HTTPError as exc:
            raise DriverConnectionError(
                f"Raritan JSON-RPC request failed for {device.device_id!r}: {exc}"
            ) from exc

    async def set_outlet_state(
        self,
        device: Device,
        outlet_id: str,
        state: OutletControlAction,
    ) -> ControlResult:
        """Control a 1-based PDU outlet via Raritan JSON-RPC/SNMP fallback or ServerTech Sentry3."""
        outlet_num = _validate_outlet_id(outlet_id)
        vendor = self._resolve_vendor(device)
        audit_id = uuid4().hex
        new_state: Literal["on", "off"] = "on" if state in ("on", "cycle") else "off"

        if vendor == "servertech":
            if not device.host:
                raise DriverConnectionError(
                    f"ServerTech PDU {device.device_id!r} has no host configured"
                )
            config = SnmpConfig.from_device(device)
            tower_id = int(device.metadata.get("tower_id", 1))
            infeed_id = int(device.metadata.get("infeed_id", 1))
            status_oid = f"{OID_SENTRY3_OUTLET_STATUS}.{tower_id}.{infeed_id}.{outlet_num}"
            control_oid = f"{OID_SENTRY3_OUTLET_CONTROL}.{tower_id}.{infeed_id}.{outlet_num}"

            prev_raw = await self._snmp.get(device.host, status_oid, config)
            prev_int = _to_int(prev_raw)
            prev_state = (
                _SENTRY3_OUTLET_STATUS_MAP.get(prev_int, "unknown")
                if prev_int is not None
                else "unknown"
            )

            await self._snmp.set(device.host, control_oid, _SENTRY3_CONTROL_MAP[state], config)
            return ControlResult(
                ok=True,
                device_id=device.device_id,
                action=state,
                target=str(outlet_num),
                previous_state=prev_state,
                new_state=new_state,
                audit_id=audit_id,
                message=f"ServerTech outlet {outlet_num} action {state!r} applied via Sentry3-MIB",
            )

        # Raritan PDU2
        has_rest = bool(device.metadata.get("rest_url"))
        if has_rest:
            try:
                pstate = _RARITAN_JSONRPC_PSTATE[state]
                await self._raritan_jsonrpc(
                    device,
                    f"/model/outlet/{outlet_num - 1}",
                    "setPowerState",
                    {"pstate": pstate},
                )
                return ControlResult(
                    ok=True,
                    device_id=device.device_id,
                    action=state,
                    target=str(outlet_num),
                    previous_state="unknown",
                    new_state=new_state,
                    audit_id=audit_id,
                    message=f"Raritan outlet {outlet_num} action {state!r} applied via JSON-RPC",
                )
            except httpx.TimeoutException as exc:
                if not self._has_snmp_configured(device):
                    raise DriverTimeoutError(
                        f"Raritan JSON-RPC outlet control timed out for {device.device_id!r}: {exc}"
                    ) from exc
            except httpx.ConnectError as exc:
                if not self._has_snmp_configured(device):
                    raise DriverConnectionError(
                        f"Raritan JSON-RPC outlet control failed for {device.device_id!r}: {exc}"
                    ) from exc
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status >= 500 and self._has_snmp_configured(device):
                    pass
                elif status in (401, 403):
                    raise DriverAuthError(
                        f"Raritan JSON-RPC auth failed for {device.device_id!r} (HTTP {status})"
                    ) from exc
                else:
                    raise DriverConnectionError(
                        f"Raritan JSON-RPC HTTP {status} on outlet control for {device.device_id!r}"
                    ) from exc
            except httpx.HTTPError as exc:
                raise DriverConnectionError(
                    f"Raritan JSON-RPC outlet control error for {device.device_id!r}: {exc}"
                ) from exc

        # Raritan PDU2-MIB SNMP (either primary SNMP or automatic fallback)
        if not device.host:
            raise DriverConnectionError(
                f"Raritan PDU {device.device_id!r} has no host configured for SNMP control"
            )
        config = SnmpConfig.from_device(device)
        pdu_id = int(device.metadata.get("pdu_id", 1))
        state_oid = f"{OID_RARITAN_OUTLET_SWITCH_STATE}.{pdu_id}.{outlet_num}"
        op_oid = f"{OID_RARITAN_OUTLET_SWITCH_OP}.{pdu_id}.{outlet_num}"

        prev_raw = await self._snmp.get(device.host, state_oid, config)
        prev_int = _to_int(prev_raw)
        prev_state = (
            _RARITAN_SNMP_STATE_MAP.get(prev_int, "unknown") if prev_int is not None else "unknown"
        )

        await self._snmp.set(device.host, op_oid, _RARITAN_SNMP_SWITCH_OP[state], config)
        mode_note = "SNMP fallback (PDU2-MIB)" if has_rest else "PDU2-MIB SNMP"
        return ControlResult(
            ok=True,
            device_id=device.device_id,
            action=state,
            target=str(outlet_num),
            previous_state=prev_state,
            new_state=new_state,
            audit_id=audit_id,
            message=f"Raritan outlet {outlet_num} action {state!r} applied via {mode_note}",
        )

    async def diagnose(self, device: Device) -> DiagnosticReport:
        """Run PDU diagnostics including 3-phase overload, imbalance, and fallback checks."""
        report = await super().diagnose(device)
        alarm_codes = {a.code for a in report.threshold_breaches}
        if any(code.startswith("PHASE_OVERLOAD_") for code in alarm_codes):
            report.recommendations.append(
                "One or more PDU phases exceed current threshold; "
                "redistribute server loads across L1/L2/L3."
            )
        if "PHASE_IMBALANCE" in alarm_codes:
            report.recommendations.append(
                "3-phase load imbalance detected; "
                "rebalance single-phase outlets across L1, L2, and L3."
            )
        return report


__all__ = ["SmartPduDriver"]
