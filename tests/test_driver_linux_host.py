"""Unit and sysfs/subprocess tests for LinuxHostDriver (RAPL, hwmon, ipmitool)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from powerbench_mcp.drivers.base import DriverPermissionError, DriverUnsupportedError
from powerbench_mcp.drivers.linux_host import LinuxHostDriver
from powerbench_mcp.models import DataQuality, Device


def _make_linux_device(
    rapl_base: Path,
    hwmon_base: Path,
    *,
    enable_ipmi: bool = False,
    ipmi_host: str | None = None,
    max_power_cap_watts: float | None = 300.0,
) -> Device:
    meta: dict[str, Any] = {
        "rapl_base_path": str(rapl_base),
        "hwmon_base_path": str(hwmon_base),
        "enable_ipmi": enable_ipmi,
    }
    if ipmi_host is not None:
        meta["ipmi_host"] = ipmi_host
    return Device(
        device_id="host-linux-01",
        site_id="site-dc1",
        rack_id="rack-b1",
        name="Bare-Metal Xeon Host",
        device_type="linux_host",
        driver="linux_host",
        vendor="linux",
        host="localhost",
        power_role="it_load",
        max_power_cap_watts=max_power_cap_watts,
        capabilities=["measure_power", "power_cap", "thermal", "host_rapl"],
        metadata=meta,
    )


def _create_rapl_tree(
    rapl_base: Path,
    *,
    pkg_energy_uj: int = 10_000_000,
    max_energy_range_uj: int = 100_000_000,
    power_limit_uw: int = 150_000_000,
    max_power_uw: int = 250_000_000,
) -> tuple[Path, Path]:
    (rapl_base / "intel-rapl").mkdir(parents=True, exist_ok=True)
    pkg = rapl_base / "intel-rapl:0"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "name").write_text("package-0\n", encoding="utf-8")
    pkg_energy = pkg / "energy_uj"
    pkg_energy.write_text(f"{pkg_energy_uj}\n", encoding="utf-8")
    (pkg / "max_energy_range_uj").write_text(f"{max_energy_range_uj}\n", encoding="utf-8")
    (pkg / "constraint_0_power_limit_uw").write_text(f"{power_limit_uw}\n", encoding="utf-8")
    (pkg / "constraint_0_max_power_uw").write_text(f"{max_power_uw}\n", encoding="utf-8")

    # Subdomain should be recorded in subcomponents without double-counting package watts
    sub = rapl_base / "intel-rapl:0:0"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "name").write_text("core\n", encoding="utf-8")
    sub_energy = sub / "energy_uj"
    sub_energy.write_text("5000000\n", encoding="utf-8")
    (sub / "max_energy_range_uj").write_text(f"{max_energy_range_uj}\n", encoding="utf-8")
    return pkg_energy, sub_energy


def _create_hwmon_tree(hwmon_base: Path, *, include_power: bool = False) -> None:
    coretemp = hwmon_base / "hwmon0"
    coretemp.mkdir(parents=True, exist_ok=True)
    (coretemp / "name").write_text("coretemp\n", encoding="utf-8")
    (coretemp / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
    (coretemp / "temp1_input").write_text("42500\n", encoding="utf-8")
    (coretemp / "temp2_label").write_text("Core 0\n", encoding="utf-8")
    (coretemp / "temp2_input").write_text("39000\n", encoding="utf-8")
    (coretemp / "fan1_label").write_text("CPU Fan\n", encoding="utf-8")
    (coretemp / "fan1_input").write_text("2400\n", encoding="utf-8")
    (coretemp / "curr1_label").write_text("Icore\n", encoding="utf-8")
    (coretemp / "curr1_input").write_text("12500\n", encoding="utf-8")  # 12.5 A
    (coretemp / "in1_label").write_text("Vcore\n", encoding="utf-8")
    (coretemp / "in1_input").write_text("1150\n", encoding="utf-8")  # 1.15 V
    if include_power:
        (coretemp / "power1_label").write_text("Package Power\n", encoding="utf-8")
        (coretemp / "power1_input").write_text("125000000\n", encoding="utf-8")  # 125 W


async def test_rapl_cold_start_warm_poll_and_wraparound(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rapl_base = tmp_path / "powercap"
    hwmon_base = tmp_path / "hwmon"
    pkg_energy, sub_energy = _create_rapl_tree(
        rapl_base,
        pkg_energy_uj=10_000_000,
        max_energy_range_uj=100_000_000,
    )
    _create_hwmon_tree(hwmon_base, include_power=False)

    fake_clock = [1000.0]
    sleep_calls: list[float] = []

    monkeypatch.setattr(
        "powerbench_mcp.drivers.linux_host.time.monotonic",
        lambda: fake_clock[0],
    )

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        fake_clock[0] += delay
        # Advance package by 14.5 J in 0.1s (= 145.0 W) and subdomain by 8.0 J (= 80.0 W)
        pkg_energy.write_text("24500000\n", encoding="utf-8")
        sub_energy.write_text("13000000\n", encoding="utf-8")

    monkeypatch.setattr("powerbench_mcp.drivers.linux_host.asyncio.sleep", fake_sleep)

    dev = _make_linux_device(rapl_base, hwmon_base)
    driver = LinuxHostDriver()

    # 1. Cold start performs ~100ms delta sleep and returns live derived watts
    r1 = await driver.read_telemetry(dev)
    assert sleep_calls == [pytest.approx(0.1)]
    assert r1.quality_score == int(DataQuality.DERIVED)
    assert r1.protocol_used == "linux_rapl"
    assert r1.watts == pytest.approx(145.0)
    assert r1.power_cap_watts == pytest.approx(150.0)
    assert r1.temp_c == pytest.approx(42.5)
    rapl_subs = {
        sc.component_id: sc for sc in r1.subcomponents if sc.component_type == "rapl_domain"
    }
    assert rapl_subs["intel-rapl:0"].watts == pytest.approx(145.0)
    assert rapl_subs["intel-rapl:0:0"].watts == pytest.approx(80.0)

    # 2. Warm poll uses cached sample (zero sleep) and handles counter wraparound:
    # prev=24_500_000 -> +1s -> wrap across 100_000_000 to curr=4_500_000 => delta=80 J => 80 W
    pkg_energy.write_text("4500000\n", encoding="utf-8")
    sub_energy.write_text("53000000\n", encoding="utf-8")
    fake_clock[0] += 1.0

    r2 = await driver.read_telemetry(dev)
    assert len(sleep_calls) == 1  # No extra sleep on warm poll
    assert r2.watts == pytest.approx(80.0)


async def test_rapl_permission_error_falls_back_to_hwmon(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rapl_base = tmp_path / "powercap"
    hwmon_base = tmp_path / "hwmon"
    _create_rapl_tree(rapl_base)
    _create_hwmon_tree(hwmon_base, include_power=True)

    orig_read_text = Path.read_text

    def guarded_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "energy_uj":
            raise PermissionError("CVE-2020-8694 restricted energy_uj")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    dev = _make_linux_device(rapl_base, hwmon_base)
    driver = LinuxHostDriver()
    reading = await driver.read_telemetry(dev)

    assert reading.watts == pytest.approx(125.0)
    assert reading.temp_c == pytest.approx(42.5)
    assert reading.fallback_active is True
    assert reading.quality_score == int(DataQuality.FALLBACK_PROTOCOL)
    assert reading.protocol_used == "linux_hwmon_fallback"
    assert "rapl_energy_permission_denied" in reading.notes


async def test_linux_host_set_power_cap_writable_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rapl_base = tmp_path / "powercap"
    hwmon_base = tmp_path / "hwmon"
    _create_rapl_tree(rapl_base, power_limit_uw=150_000_000, max_power_uw=250_000_000)

    dev = _make_linux_device(rapl_base, hwmon_base, max_power_cap_watts=250.0)
    driver = LinuxHostDriver()

    res = await driver.set_power_cap(dev, 180.0)
    assert res.ok is True
    assert res.target == "package-0"
    assert res.previous_state == "150.00"
    assert res.new_state == "180.00"
    assert (rapl_base / "intel-rapl:0" / "constraint_0_power_limit_uw").read_text(
        encoding="utf-8"
    ).strip() == "180000000"

    with pytest.raises(ValueError, match="exceeds limit"):
        await driver.set_power_cap(dev, 260.0)

    with pytest.raises(ValueError, match="> 0"):
        await driver.set_power_cap(dev, 0.0)

    def deny_write(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name == "constraint_0_power_limit_uw":
            raise PermissionError("read-only root sysfs")
        raise AssertionError(f"Unexpected write to {self}")

    monkeypatch.setattr(Path, "write_text", deny_write)
    with pytest.raises(DriverPermissionError):
        await driver.set_power_cap(dev, 175.0)

    empty_dev = _make_linux_device(tmp_path / "missing-rapl", hwmon_base)
    with pytest.raises(DriverUnsupportedError):
        await driver.set_power_cap(empty_dev, 100.0)


async def test_ipmitool_subprocess_parsing_and_absent_binary_skip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rapl_base = tmp_path / "missing-rapl"
    hwmon_base = tmp_path / "missing-hwmon"
    dev = _make_linux_device(rapl_base, hwmon_base, enable_ipmi=True, ipmi_host="bmc.lab.local")
    driver = LinuxHostDriver()

    class FakeProc:
        def __init__(self, stdout: bytes, returncode: int = 0) -> None:
            self._stdout = stdout
            self.returncode = returncode

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._stdout, b""

    recorded_cmds: list[tuple[str, ...]] = []

    async def fake_exec(*cmd: str, **kwargs: Any) -> FakeProc:
        recorded_cmds.append(cmd)
        if "dcmi" in cmd:
            return FakeProc(b"    Instantaneous power reading: 215 Watts\n")
        if "chassis" in cmd:
            return FakeProc(b"Chassis Power is on\n")
        if "sdr" in cmd:
            return FakeProc(
                b"Inlet Temp       | 26 degrees C      | ok\n"
                b"CPU Temp         | 52 degrees C      | ok\n"
            )
        return FakeProc(b"", returncode=1)

    monkeypatch.setattr(
        "powerbench_mcp.drivers.linux_host.asyncio.create_subprocess_exec", fake_exec
    )
    reading = await driver.read_telemetry(dev)
    assert reading.watts == pytest.approx(215.0)
    assert reading.temp_c == pytest.approx(26.0)
    assert reading.quality_score == int(DataQuality.LIVE_DIRECT)
    assert reading.protocol_used == "ipmitool_dcmi"
    assert "ipmi_chassis_power=on" in reading.notes
    assert any("-H" in cmd and "bmc.lab.local" in cmd for cmd in recorded_cmds)

    # Absent ipmitool binary gracefully skips without crashing
    async def missing_exec(*cmd: str, **kwargs: Any) -> FakeProc:
        raise FileNotFoundError("ipmitool not installed")

    monkeypatch.setattr(
        "powerbench_mcp.drivers.linux_host.asyncio.create_subprocess_exec", missing_exec
    )
    reading_absent = await driver.read_telemetry(dev)
    assert reading_absent.quality_score == int(DataQuality.UNAVAILABLE)
    assert reading_absent.watts is None


async def test_local_sysfs_hwmon_smoke() -> None:
    real_hwmon = Path("/sys/class/hwmon")
    if not real_hwmon.is_dir():
        pytest.skip("/sys/class/hwmon not present in this environment")

    dev = _make_linux_device(
        Path("/nonexistent/rapl"),
        real_hwmon,
        enable_ipmi=False,
    )
    driver = LinuxHostDriver()
    reading = await driver.read_telemetry(dev)
    assert reading.device_id == "host-linux-01"
    assert 0 <= reading.quality_score <= 9
