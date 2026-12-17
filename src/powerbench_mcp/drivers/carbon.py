"""Electricity Maps grid carbon intensity client with TTL cache and fallback."""

from __future__ import annotations

import time
from typing import Any

import httpx

ELECTRICITY_MAPS_LATEST_URL = "https://api.electricitymaps.com/v3/carbon-intensity/latest"


class ElectricityMapsClient:
    """Async Electricity Maps API client with per-zone TTL cache and graceful fallback."""

    def __init__(
        self,
        api_key: str | None = None,
        default_zone: str = "US-CAL-CISO",
        default_intensity: float = 320.0,
        cache_ttl_sec: int = 900,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned_key = api_key.strip() if isinstance(api_key, str) else None
        self.api_key: str | None = cleaned_key or None
        self.default_zone: str = default_zone.strip() or "US-CAL-CISO"
        self.default_intensity: float = max(0.0, float(default_intensity))
        self.cache_ttl_sec: int = max(0, int(cache_ttl_sec))
        self._http_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._cache: dict[str, tuple[float, float, str]] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(timeout=5.0)
        return self._owned_client

    async def get_carbon_intensity(
        self,
        zone: str | None = None,
        default_intensity: float | None = None,
    ) -> tuple[float, str]:
        """Return `(intensity_gco2_kwh, source_note)` for `zone` with caching and fallback."""
        resolved_zone = (zone or self.default_zone).strip() or self.default_zone
        fallback = (
            self.default_intensity
            if default_intensity is None
            else max(0.0, float(default_intensity))
        )

        now = time.monotonic()
        if self.cache_ttl_sec > 0 and resolved_zone in self._cache:
            expires_at, cached_intensity, cached_source = self._cache[resolved_zone]
            if now < expires_at:
                return cached_intensity, f"{cached_source} (cached)"

        if not self.api_key:
            return (
                fallback,
                f"default_intensity (no Electricity Maps API key for zone {resolved_zone})",
            )

        client = self._get_client()
        try:
            response = await client.get(
                ELECTRICITY_MAPS_LATEST_URL,
                params={"zone": resolved_zone},
                headers={
                    "auth-token": self.api_key,
                    "Accept": "application/json",
                },
                timeout=5.0,
            )
            if response.status_code != 200:
                return (
                    fallback,
                    f"default_intensity (Electricity Maps HTTP {response.status_code} "
                    f"for zone {resolved_zone})",
                )
            payload: Any = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return (
                fallback,
                f"default_intensity (Electricity Maps request failed for {resolved_zone}: "
                f"{exc.__class__.__name__})",
            )

        if not isinstance(payload, dict):
            return (
                fallback,
                f"default_intensity (unexpected Electricity Maps payload for {resolved_zone})",
            )

        raw_intensity = payload.get("carbonIntensity")
        if raw_intensity is None or isinstance(raw_intensity, bool):
            return (
                fallback,
                f"default_intensity (missing carbonIntensity for {resolved_zone})",
            )
        try:
            intensity = float(raw_intensity)
        except (TypeError, ValueError):
            return (
                fallback,
                f"default_intensity (invalid carbonIntensity for {resolved_zone})",
            )

        if intensity < 0.0:
            return (
                fallback,
                f"default_intensity (negative carbonIntensity for {resolved_zone})",
            )

        source_note = f"electricity_maps:{resolved_zone}"
        if self.cache_ttl_sec > 0:
            self._cache[resolved_zone] = (now + self.cache_ttl_sec, intensity, source_note)
        return intensity, source_note

    async def close(self) -> None:
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None


__all__ = ["ELECTRICITY_MAPS_LATEST_URL", "ElectricityMapsClient"]
