"""FastMCP v1 server exposing all 8 facility power, thermal, carbon, and control tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from powerbench_mcp import __version__
from powerbench_mcp.engine import TelemetryEngine
from powerbench_mcp.models import FaultScenario, OutletControlAction, ServerPowerAction


def create_mcp_server(engine: TelemetryEngine) -> FastMCP:
    """Create and configure the FastMCP server with all 8 tools enabled."""
    mcp = FastMCP(
        "powerbench-mcp",
        version=__version__,
        instructions=(
            "Facility Power, Thermal, Sustainability & Fault-Injection MCP Server. "
            "Query normalized telemetry across UPS, 3-phase PDUs, Redfish BMCs, "
            "Cisco switches, and Linux RAPL/hwmon hosts, compute zero-double-counting "
            "rack PUE/CO2e rollups, diagnose faults, and execute audited power controls."
        ),
        mask_error_details=False,
    )

    @mcp.tool()
    async def list_devices(
        rack_id: str | None = None,
        device_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """List managed facility devices with optional rack_id and device_type filters."""
        devices = engine.list_devices(rack_id=rack_id, device_type=device_type)
        return [dev.model_dump(mode="json") for dev in devices]

    @mcp.tool()
    async def get_power_telemetry(device_id: str) -> dict[str, Any]:
        """Read normalized power, phase, battery, thermal, and carbon telemetry for a device."""
        reading = await engine.get_power_telemetry(device_id)
        return reading.model_dump(mode="json")

    @mcp.tool()
    async def get_rack_rollup(rack_id: str) -> dict[str, Any]:
        """Compute rack total IT/facility power, PUE, 3-phase imbalance, max temp, and CO2e."""
        rollup = await engine.get_rack_rollup(rack_id)
        return rollup.model_dump(mode="json")

    @mcp.tool()
    async def diagnose_device(device_id: str) -> dict[str, Any]:
        """Run connectivity, protocol fallback, battery health, and threshold diagnostics."""
        report = await engine.diagnose_device(device_id)
        return report.model_dump(mode="json")

    @mcp.tool()
    async def set_pdu_outlet_state(
        device_id: str,
        outlet_id: str,
        state: OutletControlAction,
    ) -> dict[str, Any]:
        """Switch or cycle a 1-based PDU outlet (`on`, `off`, `cycle`) with JSONL audit logging."""
        result = await engine.set_pdu_outlet_state(
            device_id=device_id,
            outlet_id=outlet_id,
            state=state,
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    async def set_server_power_state(
        device_id: str,
        action: ServerPowerAction,
    ) -> dict[str, Any]:
        """Control server power state (`on`, `graceful_shutdown`, `force_restart`) via Redfish."""
        result = await engine.set_server_power_state(
            device_id=device_id,
            action=action,
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    async def set_power_cap(device_id: str, watts: float) -> dict[str, Any]:
        """Set a hardware power cap in Watts on a Redfish server or Linux RAPL host."""
        result = await engine.set_power_cap(device_id=device_id, watts=watts)
        return result.model_dump(mode="json")

    @mcp.tool()
    async def inject_fault(scenario: FaultScenario) -> dict[str, Any]:
        """Inject a deterministic fault scenario in `--mock` mode (or reset to normal)."""
        return await engine.inject_fault(scenario)

    return mcp


__all__ = ["create_mcp_server"]
