"""Tests for canonical models, config loader, JSONL audit logger, and PySnmpClient."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from pysnmp.hlapi.v3arch.asyncio import (  # type: ignore[import-untyped]
    EndOfMibView,
    Integer32,
    NoSuchInstance,
    NoSuchObject,
    ObjectIdentity,
    OctetString,
)
from pysnmp.proto import errind  # type: ignore[import-untyped]

from powerbench_mcp.audit import AuditLogger, AuditRecord, resolve_audit_log_path
from powerbench_mcp.config import CarbonConfig, PowerbenchConfig, load_config
from powerbench_mcp.drivers.base import (
    DriverAuthError,
    DriverConnectionError,
    DriverError,
    DriverPermissionError,
    DriverTimeoutError,
)
from powerbench_mcp.drivers.snmp_client import PySnmpClient, SnmpConfig
from powerbench_mcp.models import (
    DataQuality,
    Device,
    Rack,
    Site,
    SubComponent,
    TelemetryReading,
    compute_co2e_kg_hr,
    compute_phase_imbalance_pct,
    compute_pue_estimate,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG_PATH = REPO_ROOT / "configs" / "facility.example.yaml"


def test_data_quality_enum_values() -> None:
    assert int(DataQuality.LIVE_DIRECT) == 9
    assert int(DataQuality.LIVE_AGGREGATED) == 8
    assert int(DataQuality.DERIVED) == 7
    assert int(DataQuality.FALLBACK_PROTOCOL) == 5
    assert int(DataQuality.CACHED_STALE) == 2
    assert int(DataQuality.SIMULATED) == 1
    assert int(DataQuality.UNAVAILABLE) == 0


def test_four_tier_hierarchy_and_disjoint_phases_validator() -> None:
    site = Site(site_id="s1", name="Main DC", facility_overhead_watts=500.0)
    rack = Rack(rack_id="r1", site_id="s1", name="Rack 1", rated_kw=20.0)
    outlet = SubComponent(
        component_id="pdu-1-outlet-1",
        component_type="outlet",
        name="Outlet 1",
        outlet_number=1,
        state="on",
        watts=300.0,
    )
    phase_l1 = SubComponent(
        component_id="pdu-1-L1",
        component_type="phase",
        name="Phase L1",
        phase="L1",
        amps=6.8,
        volts=208.0,
        watts=1400.0,
    )
    device = Device(
        device_id="pdu-1",
        site_id=site.site_id,
        rack_id=rack.rack_id,
        name="Rack PDU",
        device_type="pdu",
        driver="pdu_smart",
        capabilities=["measure_power", "three_phase", "outlet_control"],
        power_role="distribution",
        subcomponents=[outlet],
    )
    assert device.power_role == "distribution"

    reading = TelemetryReading(
        device_id=device.device_id,
        site_id=site.site_id,
        rack_id=rack.rack_id,
        device_type="pdu",
        power_role="distribution",
        watts=2000.0,
        carbon_intensity_gco2_kwh=300.0,
        phases={"L1": phase_l1},
        subcomponents=[outlet],
        quality_score=int(DataQuality.LIVE_DIRECT),
        protocol_used="raritan_jsonrpc",
    )
    assert reading.estimated_co2e_kg_hr == pytest.approx(0.6)

    with pytest.raises(ValidationError, match="TelemetryReading.phases"):
        TelemetryReading(
            device_id="pdu-1",
            site_id="s1",
            rack_id="r1",
            device_type="pdu",
            subcomponents=[phase_l1],
            quality_score=9,
            protocol_used="test",
        )

    with pytest.raises(ValidationError, match="component_type='phase'"):
        TelemetryReading(
            device_id="pdu-1",
            site_id="s1",
            rack_id="r1",
            device_type="pdu",
            phases={"L1": outlet},
            quality_score=9,
            protocol_used="test",
        )

    with pytest.raises(ValidationError, match="mismatched SubComponent.phase"):
        TelemetryReading(
            device_id="pdu-1",
            site_id="s1",
            rack_id="r1",
            device_type="pdu",
            phases={
                "L2": SubComponent(
                    component_id="p1",
                    component_type="phase",
                    name="Phase L1",
                    phase="L1",
                )
            },
            quality_score=9,
            protocol_used="test",
        )


def test_compute_helpers() -> None:
    assert compute_co2e_kg_hr(None, 320.0) is None
    assert compute_co2e_kg_hr(1000.0, None) is None
    assert compute_co2e_kg_hr(2500.0, 400.0) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        compute_co2e_kg_hr(-1.0, 320.0)
    with pytest.raises(ValueError):
        compute_co2e_kg_hr(100.0, -5.0)

    assert compute_pue_estimate(4000.0, 0.28, site_overhead_watts=400.0, rack_count=2) == (
        pytest.approx(1.33)
    )
    assert compute_pue_estimate(0.0, 0.28, site_overhead_watts=400.0, rack_count=2) == (
        pytest.approx(1.28)
    )

    assert compute_phase_imbalance_pct({}) == 0.0
    assert compute_phase_imbalance_pct({"L1": 0.0, "L2": 0.0, "L3": 0.0}) == 0.0
    assert compute_phase_imbalance_pct({"L1": 10.0, "L2": 10.0, "L3": 10.0}) == pytest.approx(0.0)
    imbalance = compute_phase_imbalance_pct({"L1": 28.4, "L2": 4.2, "L3": 3.9})
    assert imbalance > 130.0


def test_load_config_example_yaml_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ELECTRICITY_MAPS_API_KEY", "em-test-secret-123")
    cfg = load_config(EXAMPLE_CONFIG_PATH)

    assert isinstance(cfg, PowerbenchConfig)
    assert cfg.site.site_id == "site-dc1"
    assert cfg.site.racks == ["rack-a1", "rack-b1"]
    assert len(cfg.racks) == 2
    assert len(cfg.devices) == 6
    assert cfg.carbon.electricity_maps_api_key == "em-test-secret-123"

    racks_by_id = {r.rack_id: r for r in cfg.racks}
    assert "ups-apc-01" in racks_by_id["rack-a1"].device_ids
    assert "host-linux-01" in racks_by_id["rack-b1"].device_ids

    # JSON config via POWERBENCH_CONFIG env var
    json_cfg_path = tmp_path / "facility.json"
    json_cfg_path.write_text(
        json.dumps(
            {
                "site": {"site_id": "s-json", "name": "JSON DC"},
                "racks": [{"rack_id": "r-1", "site_id": "s-json", "name": "Rack 1"}],
                "devices": [
                    {
                        "device_id": "d-1",
                        "site_id": "s-json",
                        "rack_id": "r-1",
                        "name": "Host 1",
                        "device_type": "linux_host",
                        "driver": "linux_host",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("POWERBENCH_CONFIG", str(json_cfg_path))
    monkeypatch.delenv("ELECTRICITY_MAPS_API_KEY", raising=False)
    loaded_json = load_config()
    assert loaded_json.site.site_id == "s-json"
    assert loaded_json.carbon.electricity_maps_api_key is None
    assert loaded_json.devices[0].device_id == "d-1"

    # Explicit api_key takes precedence over env var
    monkeypatch.setenv("ELECTRICITY_MAPS_API_KEY", "env-key")
    c_cfg = CarbonConfig(electricity_maps_api_key="explicit-key")
    assert c_cfg.electricity_maps_api_key == "explicit-key"


def test_load_config_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("POWERBENCH_CONFIG", raising=False)
    with pytest.raises(FileNotFoundError):
        load_config()

    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "does-not-exist.yaml")

    bad_root = tmp_path / "bad.yaml"
    bad_root.write_text("- just-a-list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        load_config(bad_root)

    with pytest.raises(ValidationError, match="unknown rack_id"):
        PowerbenchConfig(
            site=Site(site_id="s1", name="DC"),
            racks=[Rack(rack_id="r1", site_id="s1", name="R1")],
            devices=[
                Device(
                    device_id="d1",
                    site_id="s1",
                    rack_id="missing-rack",
                    name="D1",
                    device_type="linux_host",
                    driver="linux_host",
                )
            ],
        )


def test_audit_logger_resolution_redaction_and_persistence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("POWERBENCH_AUDIT_LOG", raising=False)
    default_path = resolve_audit_log_path()
    assert default_path.name == "audit.jsonl"
    assert "powerbench-mcp" in str(default_path)

    env_log = tmp_path / "env" / "audit.jsonl"
    monkeypatch.setenv("POWERBENCH_AUDIT_LOG", str(env_log))
    assert resolve_audit_log_path() == env_log

    explicit_log = tmp_path / "explicit" / "audit.jsonl"
    assert resolve_audit_log_path(explicit_log) == explicit_log

    logger = AuditLogger(explicit_log)
    rec1 = logger.log(
        mode="live",
        tool="set_pdu_outlet_state",
        device_id="pdu-raritan-01",
        target_id="3",
        parameters={
            "state": "cycle",
            "password": "super-secret-password",
            "snmp_write_community": "private-write",
            "nested": {
                "auth_key": "k1",
                "priv_key": "k2",
                "api_token": "tok",
                "safe": "visible",
            },
            "items": [{"secret_value": "abc", "outlet": 3}],
        },
        outcome="success",
        message="cycled outlet 3",
    )
    assert rec1.parameters["password"] == "***REDACTED***"
    assert rec1.parameters["snmp_write_community"] == "***REDACTED***"
    assert rec1.parameters["nested"]["auth_key"] == "***REDACTED***"
    assert rec1.parameters["nested"]["priv_key"] == "***REDACTED***"
    assert rec1.parameters["nested"]["api_token"] == "***REDACTED***"
    assert rec1.parameters["nested"]["safe"] == "visible"
    assert rec1.parameters["items"][0]["secret_value"] == "***REDACTED***"
    assert rec1.parameters["items"][0]["outlet"] == 3
    assert rec1.parameters["state"] == "cycle"

    # Immediate durability on disk
    lines = explicit_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = AuditRecord.model_validate_json(lines[0])
    assert parsed.audit_id == rec1.audit_id
    assert parsed.parameters["password"] == "***REDACTED***"

    rec2 = logger.log(
        mode="mock",
        tool="set_power_cap",
        device_id="srv-gpu-01",
        parameters={"watts": 3000},
        outcome="success",
        message="capped",
    )
    rec3 = logger.log(
        mode="mock",
        tool="inject_fault",
        device_id="simulator",
        target_id="mains_failure",
        outcome="success",
        message="injected",
    )

    assert logger.read_recent(0) == []
    recent = logger.read_recent(2)
    assert [r.audit_id for r in recent] == [rec2.audit_id, rec3.audit_id]


async def test_pysnmp_client_sentinels_and_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    client = PySnmpClient()
    cfg = SnmpConfig(version="2c", community="public", port=161)

    async def fake_create_target(host: str, config: SnmpConfig) -> object:
        return object()

    monkeypatch.setattr(client, "_create_target", fake_create_target)

    async def fake_get_cmd(
        engine: Any,
        auth_data: Any,
        target: Any,
        context: Any,
        *var_binds_req: Any,
        lookupMib: bool = False,
    ) -> tuple[Any, Any, Any, list[tuple[Any, Any]]]:
        return (
            None,
            0,
            0,
            [
                (ObjectIdentity(".1.3.6.1.2.1.33.1.4.4.1.4.1"), Integer32(4200)),
                (ObjectIdentity(".1.3.6.1.2.1.33.1.2.1.0"), NoSuchObject()),
                (ObjectIdentity(".1.3.6.1.2.1.33.1.2.2.0"), NoSuchInstance()),
                (ObjectIdentity(".1.3.6.1.2.1.33.1.2.3.0"), EndOfMibView()),
                (ObjectIdentity(".1.3.6.1.2.1.1.1.0"), OctetString("Smart-UPS")),
            ],
        )

    monkeypatch.setattr("powerbench_mcp.drivers.snmp_client.get_cmd", fake_get_cmd)

    oids = [
        ".1.3.6.1.2.1.33.1.4.4.1.4.1",
        ".1.3.6.1.2.1.33.1.2.1.0",
        ".1.3.6.1.2.1.33.1.2.2.0",
        ".1.3.6.1.2.1.33.1.2.3.0",
        ".1.3.6.1.2.1.1.1.0",
    ]
    res = await client.get_many("ups.local", oids, cfg)
    assert res[".1.3.6.1.2.1.33.1.4.4.1.4.1"] == 4200
    assert res[".1.3.6.1.2.1.33.1.2.1.0"] is None
    assert res[".1.3.6.1.2.1.33.1.2.2.0"] is None
    assert res[".1.3.6.1.2.1.33.1.2.3.0"] is None
    assert res[".1.3.6.1.2.1.1.1.0"] == "Smart-UPS"

    async def fake_walk_cmd(*args: Any, **kwargs: Any) -> Any:
        yield (
            None,
            0,
            0,
            [
                ("1.3.6.1.4.1.13742.6.5.2.4.1.4.1.1.1.5", Integer32(1400)),
                ("1.3.6.1.4.1.13742.6.5.2.4.1.4.1.1.2.5", EndOfMibView()),
                ("1.3.6.1.4.1.13742.6.5.2.4.1.4.1.1.3.5", SimpleNamespace(isValue=False)),
            ],
        )

    monkeypatch.setattr("powerbench_mcp.drivers.snmp_client.walk_cmd", fake_walk_cmd)
    walked = await client.walk("pdu.local", ".1.3.6.1.4.1.13742.6.5.2.4.1.4", cfg)
    assert walked == {".1.3.6.1.4.1.13742.6.5.2.4.1.4.1.1.1.5": 1400}

    recorded_sets: list[tuple[Any, Any]] = []

    async def fake_set_cmd(
        engine: Any,
        auth_data: Any,
        target: Any,
        context: Any,
        var_bind: Any,
        lookupMib: bool = False,
    ) -> tuple[Any, Any, Any, list[Any]]:
        recorded_sets.append((auth_data, var_bind))
        return (None, 0, 0, [])

    monkeypatch.setattr("powerbench_mcp.drivers.snmp_client.set_cmd", fake_set_cmd)
    write_cfg = SnmpConfig(version="2c", community="public", write_community="private")
    await client.set("pdu.local", ".1.3.6.1.4.1.13742.6.4.1.2.1.2.1.1", 1, write_cfg)
    assert len(recorded_sets) == 1
    assert str(recorded_sets[0][0].communityName) == "private"


@pytest.mark.parametrize(
    ("error_indication", "error_status", "expected_exc"),
    [
        (errind.requestTimedOut, 0, DriverTimeoutError),
        (errind.authenticationError, 0, DriverAuthError),
        (errind.unknownCommunityName, 0, DriverAuthError),
        (errind.otherError, 0, DriverConnectionError),
        (None, 6, DriverAuthError),
        (None, 16, DriverAuthError),
        (None, 17, DriverPermissionError),
        (None, 5, DriverError),
    ],
)
async def test_pysnmp_client_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
    error_indication: Any,
    error_status: int,
    expected_exc: type[DriverError],
) -> None:
    client = PySnmpClient()
    cfg = SnmpConfig(version="2c", community="public")

    async def fake_create_target(host: str, config: SnmpConfig) -> object:
        return object()

    monkeypatch.setattr(client, "_create_target", fake_create_target)

    async def fake_get_cmd(*args: Any, **kwargs: Any) -> tuple[Any, Any, Any, list[Any]]:
        return (error_indication, error_status, 1, [])

    monkeypatch.setattr("powerbench_mcp.drivers.snmp_client.get_cmd", fake_get_cmd)

    with pytest.raises(expected_exc):
        await client.get("host.local", ".1.3.6.1.2.1.1.1.0", cfg)


async def test_pysnmp_client_v3_missing_user_raises_auth_error() -> None:
    client = PySnmpClient()
    cfg = SnmpConfig(version="3", v3_user=None)
    with pytest.raises(DriverAuthError, match="snmp_v3_user"):
        await client.get("host.local", ".1.3.6.1.2.1.1.1.0", cfg)
