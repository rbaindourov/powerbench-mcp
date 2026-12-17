"""Prometheus CollectorRegistry exporter and Starlette /metrics + /health ASGI app."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping

from prometheus_client import CollectorRegistry, Gauge, generate_latest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from powerbench_mcp.engine import TelemetryEngine
from powerbench_mcp.models import RackRollup, TelemetryReading

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class PrometheusExporter:
    """Dedicated-registry Prometheus Gauge exporter with stale-label eviction."""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry: CollectorRegistry = registry if registry is not None else CollectorRegistry()
        self._lock = threading.Lock()
        self._has_snapshot: bool = False

        self.watts = Gauge(
            "powerbench_watts",
            "Instantaneous active power draw in Watts",
            ["site", "rack", "device_id", "device_type", "power_role", "sensor", "quality"],
            registry=self.registry,
        )
        self.phase_amps = Gauge(
            "powerbench_phase_amps",
            "Electrical current in Amperes per 3-phase line",
            ["site", "rack", "device_id", "device_type", "phase", "quality"],
            registry=self.registry,
        )
        self.ups_runtime_seconds = Gauge(
            "powerbench_ups_runtime_seconds",
            "Estimated remaining UPS battery runtime in seconds",
            ["site", "rack", "device_id", "quality"],
            registry=self.registry,
        )
        self.temp_celsius = Gauge(
            "powerbench_temp_celsius",
            "Device or sensor temperature in degrees Celsius",
            ["site", "rack", "device_id", "device_type", "sensor", "quality"],
            registry=self.registry,
        )
        self.co2e_grams_per_hour = Gauge(
            "powerbench_co2e_grams_per_hour",
            "Estimated CO2e emissions rate in grams CO2e per hour",
            ["site", "rack", "device_id", "device_type", "power_role", "quality"],
            registry=self.registry,
        )
        self.data_quality_score = Gauge(
            "powerbench_data_quality_score",
            "Telemetry data quality classification score (0-9)",
            ["site", "rack", "device_id"],
            registry=self.registry,
        )
        self.rack_pue_ratio = Gauge(
            "powerbench_rack_pue_ratio",
            "Estimated rack Power Usage Effectiveness (PUE) ratio",
            ["site", "rack"],
            registry=self.registry,
        )

        self._gauges: tuple[Gauge, ...] = (
            self.watts,
            self.phase_amps,
            self.ups_runtime_seconds,
            self.temp_celsius,
            self.co2e_grams_per_hour,
            self.data_quality_score,
            self.rack_pue_ratio,
        )

    @property
    def has_snapshot(self) -> bool:
        with self._lock:
            return self._has_snapshot

    def refresh(
        self,
        readings: Iterable[TelemetryReading] | Mapping[str, TelemetryReading],
        rollups: Iterable[RackRollup] | Mapping[str, RackRollup] = (),
    ) -> None:
        """Clear all dynamic labelsets and repopulate gauges atomically."""
        reading_list = list(readings.values()) if isinstance(readings, Mapping) else list(readings)
        rollup_list = list(rollups.values()) if isinstance(rollups, Mapping) else list(rollups)

        with self._lock:
            for gauge in self._gauges:
                gauge.clear()

            for r in reading_list:
                q_str = str(r.quality_score)

                self.data_quality_score.labels(
                    site=r.site_id,
                    rack=r.rack_id,
                    device_id=r.device_id,
                ).set(float(r.quality_score))

                if r.watts is not None:
                    self.watts.labels(
                        site=r.site_id,
                        rack=r.rack_id,
                        device_id=r.device_id,
                        device_type=r.device_type,
                        power_role=r.power_role,
                        sensor="total",
                        quality=q_str,
                    ).set(float(r.watts))

                for sc in r.subcomponents:
                    if sc.watts is not None and sc.component_id != "total":
                        self.watts.labels(
                            site=r.site_id,
                            rack=r.rack_id,
                            device_id=r.device_id,
                            device_type=r.device_type,
                            power_role=r.power_role,
                            sensor=sc.component_id,
                            quality=str(sc.quality),
                        ).set(float(sc.watts))
                    if sc.temp_c is not None and sc.component_id != "ambient":
                        self.temp_celsius.labels(
                            site=r.site_id,
                            rack=r.rack_id,
                            device_id=r.device_id,
                            device_type=r.device_type,
                            sensor=sc.component_id,
                            quality=str(sc.quality),
                        ).set(float(sc.temp_c))

                for phase_name, phase_sc in r.phases.items():
                    if phase_sc.amps is not None:
                        self.phase_amps.labels(
                            site=r.site_id,
                            rack=r.rack_id,
                            device_id=r.device_id,
                            device_type=r.device_type,
                            phase=phase_name,
                            quality=q_str,
                        ).set(float(phase_sc.amps))

                if r.battery_runtime_sec is not None:
                    self.ups_runtime_seconds.labels(
                        site=r.site_id,
                        rack=r.rack_id,
                        device_id=r.device_id,
                        quality=q_str,
                    ).set(float(r.battery_runtime_sec))

                if r.temp_c is not None:
                    self.temp_celsius.labels(
                        site=r.site_id,
                        rack=r.rack_id,
                        device_id=r.device_id,
                        device_type=r.device_type,
                        sensor="ambient",
                        quality=q_str,
                    ).set(float(r.temp_c))

                if r.estimated_co2e_kg_hr is not None:
                    self.co2e_grams_per_hour.labels(
                        site=r.site_id,
                        rack=r.rack_id,
                        device_id=r.device_id,
                        device_type=r.device_type,
                        power_role=r.power_role,
                        quality=q_str,
                    ).set(float(r.estimated_co2e_kg_hr) * 1000.0)

            for rollup in rollup_list:
                self.rack_pue_ratio.labels(
                    site=rollup.site_id,
                    rack=rollup.rack_id,
                ).set(float(rollup.pue_estimate))

            self._has_snapshot = True

    async def refresh_from_engine(self, engine: TelemetryEngine) -> None:
        """Refresh gauges from engine (simulator in mock mode, cached snapshot in live)."""
        if engine.mock:
            await engine.poll_all()
        readings, rollups = engine.get_cached_snapshot()
        self.refresh(readings, rollups)

    def render_latest(self) -> bytes:
        """Render Prometheus exposition text atomically from dedicated registry."""
        with self._lock:
            return generate_latest(self.registry)


def create_metrics_app(
    exporter: PrometheusExporter,
    engine: TelemetryEngine,
) -> Starlette:
    """Create Starlette ASGI app exposing `/metrics` and `/health`."""

    async def metrics_endpoint(request: Request) -> Response:
        if engine.mock or not exporter.has_snapshot:
            await exporter.refresh_from_engine(engine)
        payload = exporter.render_latest()
        return Response(
            content=payload,
            status_code=200,
            media_type=PROMETHEUS_CONTENT_TYPE,
        )

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            content={
                "status": "UP",
                "service": "powerbench-mcp",
                "mode": engine.mode,
                "devices": len(engine.devices),
            },
            status_code=200,
        )

    return Starlette(
        routes=[
            Route("/metrics", metrics_endpoint, methods=["GET"]),
            Route("/health", health_endpoint, methods=["GET"]),
        ]
    )


__all__ = ["PROMETHEUS_CONTENT_TYPE", "PrometheusExporter", "create_metrics_app"]
