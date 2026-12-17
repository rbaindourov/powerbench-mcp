"""Async SNMP client abstraction and pysnmp v7 (`v3arch.asyncio`) implementation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal, Protocol, runtime_checkable

from pyasn1.type import univ  # type: ignore[import-untyped]
from pydantic import BaseModel, Field
from pysnmp.error import PySnmpError  # type: ignore[import-untyped]
from pysnmp.hlapi.v3arch.asyncio import (  # type: ignore[import-untyped]
    CommunityData,
    ContextData,
    EndOfMibView,
    Integer32,
    NoSuchInstance,
    NoSuchObject,
    ObjectIdentity,
    ObjectType,
    OctetString,
    SnmpEngine,
    UdpTransportTarget,
    UsmUserData,
    get_cmd,
    set_cmd,
    usm3DESEDEPrivProtocol,
    usmAesCfb128Protocol,
    usmAesCfb192Protocol,
    usmAesCfb256Protocol,
    usmDESPrivProtocol,
    usmHMAC192SHA256AuthProtocol,
    usmHMAC256SHA384AuthProtocol,
    usmHMAC384SHA512AuthProtocol,
    usmHMACMD5AuthProtocol,
    usmHMACSHAAuthProtocol,
    usmNoAuthProtocol,
    usmNoPrivProtocol,
    walk_cmd,
)
from pysnmp.proto import errind  # type: ignore[import-untyped]

from powerbench_mcp.drivers.base import (
    DriverAuthError,
    DriverConnectionError,
    DriverError,
    DriverPermissionError,
    DriverTimeoutError,
)
from powerbench_mcp.models import Device

_AUTH_PROTO_MAP: dict[str, tuple[int, ...]] = {
    "NONE": usmNoAuthProtocol,
    "MD5": usmHMACMD5AuthProtocol,
    "SHA": usmHMACSHAAuthProtocol,
    "SHA256": usmHMAC192SHA256AuthProtocol,
    "SHA384": usmHMAC256SHA384AuthProtocol,
    "SHA512": usmHMAC384SHA512AuthProtocol,
}

_PRIV_PROTO_MAP: dict[str, tuple[int, ...]] = {
    "NONE": usmNoPrivProtocol,
    "DES": usmDESPrivProtocol,
    "3DES": usm3DESEDEPrivProtocol,
    "AES": usmAesCfb128Protocol,
    "AES128": usmAesCfb128Protocol,
    "AES192": usmAesCfb192Protocol,
    "AES256": usmAesCfb256Protocol,
}

_AUTH_ERROR_INDICATIONS = (
    errind.AuthenticationError,
    errind.AuthenticationFailure,
    errind.DecryptionError,
    errind.EncryptionError,
    errind.NoAccessEntry,
    errind.UnknownCommunityName,
    errind.UnknownSecurityName,
    errind.UnknownUserName,
    errind.UnsupportedAuthProtocol,
    errind.UnsupportedPrivProtocol,
    errind.UnsupportedSecurityLevel,
    errind.WrongDigest,
)


class SnmpConfig(BaseModel):
    """SNMPv2c/v3 target and credential parameters extracted from Device.metadata."""

    version: Literal["2c", "3"] = "2c"
    port: int = Field(default=161, ge=1, le=65535)
    community: str = "public"
    write_community: str | None = None
    v3_user: str | None = None
    v3_auth_key: str | None = None
    v3_auth_proto: str = "SHA"
    v3_priv_key: str | None = None
    v3_priv_proto: str = "AES"
    timeout: float = Field(default=2.0, gt=0.0)
    retries: int = Field(default=1, ge=0)

    @classmethod
    def from_device(cls, device: Device) -> SnmpConfig:
        """Build an SnmpConfig from `device.metadata` with sensible defaults."""
        meta = device.metadata
        raw_ver = str(meta.get("snmp_version", "2c")).strip()
        version: Literal["2c", "3"] = "3" if raw_ver == "3" else "2c"

        write_comm = meta.get("snmp_write_community")
        return cls(
            version=version,
            port=int(meta.get("snmp_port", 161)),
            community=str(meta.get("snmp_community", "public")),
            write_community=str(write_comm) if write_comm is not None else None,
            v3_user=str(meta["snmp_v3_user"]) if meta.get("snmp_v3_user") is not None else None,
            v3_auth_key=(
                str(meta["snmp_v3_auth_key"]) if meta.get("snmp_v3_auth_key") is not None else None
            ),
            v3_auth_proto=str(meta.get("snmp_v3_auth_proto", "SHA")).upper(),
            v3_priv_key=(
                str(meta["snmp_v3_priv_key"]) if meta.get("snmp_v3_priv_key") is not None else None
            ),
            v3_priv_proto=str(meta.get("snmp_v3_priv_proto", "AES")).upper(),
            timeout=float(meta.get("snmp_timeout", 2.0)),
            retries=int(meta.get("snmp_retries", 1)),
        )


@runtime_checkable
class SnmpClient(Protocol):
    """Protocol implemented by PySnmpClient and unit-test fakes."""

    async def get(self, host: str, oid: str, config: SnmpConfig) -> int | str | None:
        """Fetch a single OID scalar value or return None if absent/sentinel."""
        ...

    async def get_many(
        self,
        host: str,
        oids: Sequence[str],
        config: SnmpConfig,
    ) -> dict[str, int | str | None]:
        """Fetch multiple OIDs in a single request, preserving requested OID keys."""
        ...

    async def walk(self, host: str, base_oid: str, config: SnmpConfig) -> dict[str, int | str]:
        """Walk an OID subtree, omitting absent/sentinel varbinds."""
        ...

    async def set(self, host: str, oid: str, value: int | str, config: SnmpConfig) -> None:
        """Write an integer or octet-string value to an OID."""
        ...


def _decode_varbind_value(val: Any) -> int | str | None:
    if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
        return None
    if not getattr(val, "isValue", True):
        return None
    if isinstance(val, univ.Integer):
        return int(val)
    if hasattr(val, "prettyPrint"):
        return str(val.prettyPrint())
    return str(val)


def _raise_for_snmp_error(
    error_indication: Any,
    error_status: Any,
    error_index: Any,
    host: str,
) -> None:
    if error_indication:
        if isinstance(error_indication, errind.RequestTimedOut):
            raise DriverTimeoutError(f"SNMP request to {host} timed out: {error_indication}")
        if isinstance(error_indication, _AUTH_ERROR_INDICATIONS):
            raise DriverAuthError(f"SNMP auth failure on {host}: {error_indication}")
        raise DriverConnectionError(f"SNMP transport/engine error on {host}: {error_indication}")

    if error_status:
        status_int = int(error_status)
        status_text = (
            error_status.prettyPrint()
            if hasattr(error_status, "prettyPrint")
            else str(error_status)
        )
        # RFC 3416 error-status: 6=noAccess, 16=authorizationError, 17=notWritable
        if status_int in (6, 16):
            raise DriverAuthError(
                f"SNMP authorization error on {host} (status={status_text}, index={error_index})"
            )
        if status_int == 17:
            raise DriverPermissionError(
                f"SNMP OID not writable on {host} (status={status_text}, index={error_index})"
            )
        raise DriverError(f"SNMP PDU error on {host} (status={status_text}, index={error_index})")


def _build_auth_data(config: SnmpConfig, *, write: bool = False) -> CommunityData | UsmUserData:
    if config.version == "3":
        if not config.v3_user:
            raise DriverAuthError("SNMPv3 configured without snmp_v3_user")
        auth_proto = (
            _AUTH_PROTO_MAP.get(config.v3_auth_proto.upper(), usmHMACSHAAuthProtocol)
            if config.v3_auth_key
            else usmNoAuthProtocol
        )
        priv_proto = (
            _PRIV_PROTO_MAP.get(config.v3_priv_proto.upper(), usmAesCfb128Protocol)
            if config.v3_priv_key
            else usmNoPrivProtocol
        )
        return UsmUserData(
            config.v3_user,
            authKey=config.v3_auth_key,
            privKey=config.v3_priv_key,
            authProtocol=auth_proto,
            privProtocol=priv_proto,
        )

    community = (config.write_community or config.community) if write else config.community
    return CommunityData(community, mpModel=1)


class PySnmpClient:
    """Async SNMPv2c/v3 client backed by `pysnmp.hlapi.v3arch.asyncio`."""

    def __init__(self, engine: SnmpEngine | None = None) -> None:
        self._engine: SnmpEngine = engine or SnmpEngine()

    async def _create_target(self, host: str, config: SnmpConfig) -> UdpTransportTarget:
        try:
            return await UdpTransportTarget.create(
                (host, config.port),
                timeout=config.timeout,
                retries=config.retries,
            )
        except (OSError, PySnmpError, ValueError) as exc:
            raise DriverConnectionError(
                f"Failed to create SNMP UDP target for {host}:{config.port}: {exc}"
            ) from exc

    async def get(self, host: str, oid: str, config: SnmpConfig) -> int | str | None:
        results = await self.get_many(host, [oid], config)
        return results.get(oid)

    async def get_many(
        self,
        host: str,
        oids: Sequence[str],
        config: SnmpConfig,
    ) -> dict[str, int | str | None]:
        if not oids:
            return {}

        auth_data = _build_auth_data(config, write=False)
        target = await self._create_target(host, config)
        var_binds_req = [ObjectType(ObjectIdentity(oid)) for oid in oids]

        try:
            error_indication, error_status, error_index, var_binds = await get_cmd(
                self._engine,
                auth_data,
                target,
                ContextData(),
                *var_binds_req,
                lookupMib=False,
            )
        except TimeoutError as exc:
            raise DriverTimeoutError(f"SNMP GET to {host} timed out: {exc}") from exc
        except (OSError, PySnmpError) as exc:
            raise DriverConnectionError(f"SNMP GET failed for {host}: {exc}") from exc

        _raise_for_snmp_error(error_indication, error_status, error_index, host)

        out: dict[str, int | str | None] = {}
        for req_oid, var_bind in zip(oids, var_binds, strict=False):
            _, val = var_bind
            out[req_oid] = _decode_varbind_value(val)
        return out

    async def walk(self, host: str, base_oid: str, config: SnmpConfig) -> dict[str, int | str]:
        auth_data = _build_auth_data(config, write=False)
        target = await self._create_target(host, config)
        preserve_leading_dot = base_oid.startswith(".")

        results: dict[str, int | str] = {}
        try:
            async for error_indication, error_status, error_index, var_binds in walk_cmd(
                self._engine,
                auth_data,
                target,
                ContextData(),
                ObjectType(ObjectIdentity(base_oid)),
                lexicographicMode=False,
                lookupMib=False,
            ):
                _raise_for_snmp_error(error_indication, error_status, error_index, host)
                for name, val in var_binds:
                    decoded = _decode_varbind_value(val)
                    if decoded is None:
                        continue
                    oid_str = str(name)
                    if preserve_leading_dot and not oid_str.startswith("."):
                        oid_str = f".{oid_str}"
                    results[oid_str] = decoded
        except DriverError:
            raise
        except TimeoutError as exc:
            raise DriverTimeoutError(f"SNMP WALK to {host} timed out: {exc}") from exc
        except (OSError, PySnmpError) as exc:
            raise DriverConnectionError(f"SNMP WALK failed for {host}: {exc}") from exc

        return results

    async def set(self, host: str, oid: str, value: int | str, config: SnmpConfig) -> None:
        auth_data = _build_auth_data(config, write=True)
        target = await self._create_target(host, config)
        typed_val: Integer32 | OctetString = (
            Integer32(value) if isinstance(value, int) else OctetString(value)
        )

        try:
            error_indication, error_status, error_index, _ = await set_cmd(
                self._engine,
                auth_data,
                target,
                ContextData(),
                ObjectType(ObjectIdentity(oid), typed_val),
                lookupMib=False,
            )
        except TimeoutError as exc:
            raise DriverTimeoutError(f"SNMP SET to {host} timed out: {exc}") from exc
        except (OSError, PySnmpError) as exc:
            raise DriverConnectionError(f"SNMP SET failed for {host}: {exc}") from exc

        _raise_for_snmp_error(error_indication, error_status, error_index, host)


__all__ = ["PySnmpClient", "SnmpClient", "SnmpConfig"]
