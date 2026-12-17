"""End-to-end CLI and stdio + Prometheus /metrics integration tests."""

from __future__ import annotations

import asyncio
import socket
import subprocess
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from powerbench_mcp import __version__
from powerbench_mcp.audit import AuditRecord

REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def _wait_for_metrics_ready(port: int, timeout_sec: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    url = f"http://127.0.0.1:{port}/health"
    async with httpx.AsyncClient(timeout=1.0) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    raise TimeoutError(f"Metrics server did not become ready on {url} within {timeout_sec}s")


def test_cli_version_and_live_missing_config_exit_codes(tmp_path: Path) -> None:
    ver = subprocess.run(
        ["uv", "run", "powerbench-mcp", "--version"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert ver.returncode == 0
    assert __version__ in ver.stdout

    missing_cfg = subprocess.run(
        ["uv", "run", "powerbench-mcp", "--config", str(tmp_path / "missing.yaml")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert missing_cfg.returncode == 2
    assert "Configuration error" in missing_cfg.stderr


async def test_stdio_and_metrics_end_to_end_smoke(tmp_path: Path) -> None:
    metrics_port = _find_free_port()
    audit_path = tmp_path / "e2e-audit.jsonl"
    stderr_log = tmp_path / "e2e-stderr.log"

    with stderr_log.open("w", encoding="utf-8") as err_fh:
        transport = StdioTransport(
            command="uv",
            args=[
                "run",
                "powerbench-mcp",
                "--mock",
                "--transport",
                "stdio",
                "--metrics-port",
                str(metrics_port),
                "--audit-log",
                str(audit_path),
            ],
            cwd=str(REPO_ROOT),
            keep_alive=False,
            log_file=err_fh,
        )

        async with Client(transport) as client:
            devices = (await client.call_tool("list_devices", {})).data
            assert len(devices) == 6

            fault_res = (
                await client.call_tool("inject_fault", {"scenario": "phase_imbalance"})
            ).data
            assert fault_res["ok"] is True

            rollup = (await client.call_tool("get_rack_rollup", {"rack_id": "rack-a1"})).data
            assert rollup["total_it_watts"] == pytest.approx(7592.0)
            assert rollup["phase_imbalance_pct"] > 130.0

            outlet_res = (
                await client.call_tool(
                    "set_pdu_outlet_state",
                    {"device_id": "pdu-raritan-01", "outlet_id": "2", "state": "off"},
                )
            ).data
            assert outlet_res["ok"] is True
            assert outlet_res["new_state"] == "off"

            await _wait_for_metrics_ready(metrics_port)
            metrics_resp = httpx.get(f"http://127.0.0.1:{metrics_port}/metrics", timeout=5.0)
            assert metrics_resp.status_code == 200
            body = metrics_resp.text
            for metric in (
                "powerbench_watts",
                "powerbench_phase_amps",
                "powerbench_ups_runtime_seconds",
                "powerbench_temp_celsius",
                "powerbench_co2e_grams_per_hour",
            ):
                assert metric in body
            # 7592.0 W from phase_imbalance minus 300.0 W from turning outlet 2 off = 7292.0 W
            assert "7292.0" in body

    # Verify JSONL audit log persisted both mutating calls
    assert audit_path.is_file()
    lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    records = [AuditRecord.model_validate_json(ln) for ln in lines]
    assert [(r.tool, r.outcome) for r in records] == [
        ("inject_fault", "success"),
        ("set_pdu_outlet_state", "success"),
    ]
