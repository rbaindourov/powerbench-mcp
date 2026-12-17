"""Configuration loader and topology validator for powerbench-mcp."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator

from powerbench_mcp.models import Device, Rack, Site


class CarbonConfig(BaseModel):
    """Electricity Maps carbon intensity client configuration."""

    electricity_maps_api_key: str | None = None
    zone: str = "US-CAL-CISO"
    cache_ttl_sec: int = Field(default=900, ge=0)

    @model_validator(mode="after")
    def _resolve_api_key_from_env(self) -> CarbonConfig:
        if not self.electricity_maps_api_key:
            env_key = os.environ.get("ELECTRICITY_MAPS_API_KEY", "").strip()
            self.electricity_maps_api_key = env_key or None
        return self


class PowerbenchConfig(BaseModel):
    """Root facility configuration combining site, racks, devices, carbon, and audit."""

    site: Site
    racks: list[Rack] = Field(default_factory=list)
    devices: list[Device] = Field(default_factory=list)
    carbon: CarbonConfig = Field(default_factory=CarbonConfig)
    poll_interval_sec: float = Field(default=15.0, gt=0.0)
    audit_log_path: Path | None = None

    @model_validator(mode="after")
    def _validate_topology_linkage(self) -> PowerbenchConfig:
        rack_map: dict[str, Rack] = {}
        for rack in self.racks:
            if rack.rack_id in rack_map:
                raise ValueError(f"Duplicate rack_id: {rack.rack_id!r}")
            if rack.site_id != self.site.site_id:
                raise ValueError(
                    f"Rack {rack.rack_id!r} references site_id={rack.site_id!r}, "
                    f"expected {self.site.site_id!r}"
                )
            rack_map[rack.rack_id] = rack

        if not self.site.racks:
            self.site.racks = list(rack_map.keys())
        else:
            for rack_id in self.site.racks:
                if rack_id not in rack_map:
                    raise ValueError(
                        f"Site {self.site.site_id!r} lists unknown rack_id={rack_id!r}"
                    )

        device_ids: set[str] = set()
        devices_by_rack: dict[str, list[str]] = {rid: [] for rid in rack_map}
        for device in self.devices:
            if device.device_id in device_ids:
                raise ValueError(f"Duplicate device_id: {device.device_id!r}")
            device_ids.add(device.device_id)
            if device.site_id != self.site.site_id:
                raise ValueError(
                    f"Device {device.device_id!r} references site_id={device.site_id!r}, "
                    f"expected {self.site.site_id!r}"
                )
            if device.rack_id not in rack_map:
                raise ValueError(
                    f"Device {device.device_id!r} references unknown rack_id={device.rack_id!r}"
                )
            devices_by_rack[device.rack_id].append(device.device_id)

        for rack_id, rack in rack_map.items():
            if not rack.device_ids:
                rack.device_ids = devices_by_rack[rack_id]
            else:
                for dev_id in rack.device_ids:
                    if dev_id not in device_ids:
                        raise ValueError(f"Rack {rack_id!r} lists unknown device_id={dev_id!r}")
                    if dev_id not in devices_by_rack[rack_id]:
                        raise ValueError(
                            f"Rack {rack_id!r} lists device_id={dev_id!r} "
                            "which is assigned to a different rack"
                        )

        return self


def load_config(path: Path | str | None = None) -> PowerbenchConfig:
    """Load and validate PowerbenchConfig from YAML or JSON.

    Resolution order:
      1. Explicit `path` argument
      2. `POWERBENCH_CONFIG` environment variable
    """
    resolved_raw = path if path is not None else os.environ.get("POWERBENCH_CONFIG")
    if not resolved_raw:
        raise FileNotFoundError(
            "No configuration file specified and POWERBENCH_CONFIG environment variable is unset"
        )

    config_path = Path(resolved_raw).expanduser()
    if not config_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    raw_text = config_path.read_text(encoding="utf-8")
    suffix = config_path.suffix.lower()

    data: Any = json.loads(raw_text) if suffix == ".json" else yaml.safe_load(raw_text)

    if not isinstance(data, dict):
        raise ValueError(
            f"Configuration root in {config_path} must be a mapping, got {type(data).__name__}"
        )

    return PowerbenchConfig.model_validate(data)


__all__ = ["CarbonConfig", "PowerbenchConfig", "load_config"]
