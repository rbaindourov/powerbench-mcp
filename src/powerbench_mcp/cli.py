"""Typer CLI entrypoint for powerbench-mcp."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
import uvicorn

from powerbench_mcp import __version__
from powerbench_mcp.config import PowerbenchConfig, load_config
from powerbench_mcp.engine import TelemetryEngine
from powerbench_mcp.exporter import PrometheusExporter, create_metrics_app
from powerbench_mcp.server import create_mcp_server

TransportType = Literal["stdio", "sse", "streamable-http", "http"]

logger = logging.getLogger("powerbench_mcp.cli")

STDERR_UVICORN_LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "%(levelprefix)s %(message)s",
            "use_colors": False,
        },
        "access": {
            "()": "uvicorn.logging.AccessFormatter",
            "fmt": '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
            "use_colors": False,
        },
    },
    "handlers": {
        "default": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
        },
        "access": {
            "formatter": "access",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
        },
    },
    "loggers": {
        "uvicorn": {"handlers": ["default"], "level": "WARNING", "propagate": False},
        "uvicorn.error": {"level": "WARNING"},
        "uvicorn.access": {"handlers": ["access"], "level": "WARNING", "propagate": False},
    },
}


def configure_stderr_logging(level: int = logging.INFO) -> None:
    """Route all root, HTTP, FastMCP, and Uvicorn logs exclusively to stderr."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    for name in (
        "httpx",
        "httpcore",
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
        "fastmcp",
        "mcp",
    ):
        sub_logger = logging.getLogger(name)
        sub_logger.handlers.clear()
        sub_logger.addHandler(handler)
        sub_logger.propagate = False
        if name.startswith("uvicorn") or name in ("httpx", "httpcore"):
            sub_logger.setLevel(logging.WARNING)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"powerbench-mcp {__version__}")
        raise typer.Exit(code=0)


async def _serve_all(
    *,
    engine: TelemetryEngine,
    transport: TransportType,
    host: str,
    port: int,
    metrics_host: str,
    metrics_port: int | None,
    poll_interval: float,
) -> None:
    mcp = create_mcp_server(engine)
    stop_event = asyncio.Event()

    exporter: PrometheusExporter | None = None
    metrics_server: uvicorn.Server | None = None
    if metrics_port is not None:
        exporter = PrometheusExporter()
        metrics_app = create_metrics_app(exporter, engine)
        uv_cfg = uvicorn.Config(
            metrics_app,
            host=metrics_host,
            port=metrics_port,
            log_config=STDERR_UVICORN_LOG_CONFIG,
            access_log=False,
        )
        metrics_server = uvicorn.Server(uv_cfg)

    async def _run_mcp() -> None:
        try:
            if transport == "stdio":
                await mcp.run_stdio_async(show_banner=False)
            else:
                await mcp.run_http_async(
                    show_banner=False,
                    transport=transport,
                    host=host,
                    port=port,
                    uvicorn_config={"log_config": STDERR_UVICORN_LOG_CONFIG},
                )
        finally:
            stop_event.set()
            if metrics_server is not None:
                metrics_server.should_exit = True

    async def _run_poll_loop() -> None:
        while not stop_event.is_set():
            try:
                await engine.poll_all()
                if exporter is not None:
                    readings, rollups = engine.get_cached_snapshot()
                    exporter.refresh(readings, rollups)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background telemetry poll error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
            except TimeoutError:
                continue

    tasks = [_run_mcp()]
    if metrics_server is not None:
        tasks.append(metrics_server.serve())
    if not engine.mock:
        tasks.append(_run_poll_loop())

    try:
        await asyncio.gather(*tasks)
    finally:
        stop_event.set()
        await engine.close()


app = typer.Typer(
    name="powerbench-mcp",
    add_completion=False,
    help="Clean-room Facility Power, Thermal, Sustainability & Fault-Injection MCP Server.",
)


@app.command()
def run_server(
    mock: Annotated[
        bool,
        typer.Option(
            "--mock",
            help="Run deterministic 6-device mock simulator with fault injection.",
        ),
    ] = False,
    transport: Annotated[
        TransportType,
        typer.Option("--transport", help="MCP transport: stdio, sse, streamable-http, or http."),
    ] = "stdio",
    host: Annotated[
        str,
        typer.Option("--host", help="Bind host for HTTP/SSE MCP transport."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", min=1, max=65535, help="Bind port for HTTP/SSE MCP transport."),
    ] = 9198,
    metrics_host: Annotated[
        str,
        typer.Option("--metrics-host", help="Bind host for Prometheus /metrics & /health server."),
    ] = "127.0.0.1",
    metrics_port: Annotated[
        int | None,
        typer.Option(
            "--metrics-port",
            min=1,
            max=65535,
            help="Enable Prometheus /metrics & /health ASGI server on this port.",
        ),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            envvar="POWERBENCH_CONFIG",
            help="Path to facility YAML/JSON configuration (required in live mode).",
        ),
    ] = None,
    audit_log: Annotated[
        Path | None,
        typer.Option(
            "--audit-log",
            envvar="POWERBENCH_AUDIT_LOG",
            help="Path to JSONL control audit log.",
        ),
    ] = None,
    poll_interval: Annotated[
        float,
        typer.Option(
            "--poll-interval",
            help="Background telemetry poll interval in seconds (live mode).",
        ),
    ] = 15.0,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Print version and exit.",
        ),
    ] = False,
) -> None:
    """Start the powerbench-mcp server and optional Prometheus /metrics exporter."""
    del version
    if poll_interval <= 0.0:
        raise typer.BadParameter(
            "--poll-interval must be greater than 0",
            param_hint="--poll-interval",
        )
    configure_stderr_logging()

    loaded_config: PowerbenchConfig | None = None
    if not mock or config is not None:
        try:
            loaded_config = load_config(config)
        except (FileNotFoundError, ValueError) as exc:
            typer.echo(f"Configuration error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    engine = TelemetryEngine(
        config=loaded_config,
        mock=mock,
        audit_log_path=audit_log,
    )

    try:
        asyncio.run(
            _serve_all(
                engine=engine,
                transport=transport,
                host=host,
                port=port,
                metrics_host=metrics_host,
                metrics_port=metrics_port,
                poll_interval=poll_interval,
            )
        )
    except KeyboardInterrupt:
        logger.info("Interrupted; shutting down powerbench-mcp.")


def main() -> None:
    """Console script entrypoint."""
    app()


__all__ = ["STDERR_UVICORN_LOG_CONFIG", "app", "configure_stderr_logging", "main"]
