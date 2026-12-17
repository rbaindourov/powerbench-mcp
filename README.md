# powerbench-mcp

[![Clean-Room](https://img.shields.io/badge/implementation-100%25%20clean--room-2ea44f)](./NOTICE)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![CI](https://github.com/rbaindourov/powerbench-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/rbaindourov/powerbench-mcp/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)](https://www.python.org/downloads/)
[![PyPI](https://img.shields.io/pypi/v/powerbench-mcp.svg)](https://pypi.org/project/powerbench-mcp/)

**Clean-room Facility Power, Thermal, CO2e Sustainability & Fault-Injection MCP Server + Prometheus/Grafana Exporter.**

`powerbench-mcp` gives AI agents (Claude Desktop, Cursor, Antigravity, Cisco Intersight MCP workflows) and observability stacks a unified, strongly typed interface across **UPS systems, 3-phase smart PDUs, DMTF Redfish BMCs, Cisco Nexus switches, Electricity Maps grid carbon intensity, and Linux RAPL/hwmon hosts**—plus a zero-hardware `--mock` fault-injection bench that boots in under 30 seconds.

---

## Architecture

```mermaid
flowchart LR
    Agent["AI Agent\n(Claude / Cursor / Antigravity / Intersight MCP)"]
    MCP["FastMCP v1 Server\n(8 Tools · stdio | sse | streamable-http)"]
    Audit["AuditLogger\n(Redacted JSONL)"]
    Engine["TelemetryEngine\n(4-Tier Topology · PUE · CO2e · Quality 0–9)"]

    subgraph Sources["Telemetry & Control Plane"]
        Mock["MockFacilitySimulator\n(--mock: 6 Devices · 5 Fault Scenarios)"]
        D1["ups_snmp\nRFC 1628 · APC · Eaton"]
        D2["pdu_smart\nRaritan REST→SNMP · Sentry3"]
        D3["redfish_bmc\nPower · Thermal · Reset · Cap"]
        D4["cisco_switch + carbon\nNX-API · ENTITY/FRU · Electricity Maps"]
        D5["linux_host\nIntel RAPL · hwmon · ipmitool"]
    end

    Prom["Prometheus Exporter\n(:9199 /metrics & /health)"]
    Graf["Grafana Dashboard\n(uid: powerbench-sustainability)"]

    Agent <-->|"MCP JSON-RPC"| MCP
    MCP --> Engine
    Engine --> Audit
    Engine <--> Mock
    Engine <--> D1
    Engine <--> D2
    Engine <--> D3
    Engine <--> D4
    Engine <--> D5
    Engine --> Prom
    Prom -->|"15s scrape"| Graf
```

### Key Design Guarantees

- **Zero Double-Counting (`power_role` Precedence)**: `RackRollup` and the Grafana dashboard distinguish `distribution` (PDUs), `it_load` (servers/hosts), `network` (switches), and `ups`. When a rack has a smart PDU (`distribution`), rack IT load equals the PDU reading; bare-metal racks without a PDU sum `it_load + network` directly; `ups` devices never inflate IT watts.
- **Canonical Data Quality Classification (`0`–`9`)**: Every `TelemetryReading` carries a `quality_score` (`9` = `LIVE_DIRECT`, `8` = `LIVE_AGGREGATED`, `7` = `DERIVED`, `5` = `FALLBACK_PROTOCOL`, `2` = `CACHED_STALE`, `1` = `SIMULATED`, `0` = `UNAVAILABLE`), with stale-label eviction on Prometheus gauges.
- **Audited Write Guardrails**: `set_pdu_outlet_state`, `set_server_power_state`, and `set_power_cap` validate device capabilities and append UUID-linked, secret-redacted records to JSONL (`~/.local/state/powerbench-mcp/audit.jsonl` or `POWERBENCH_AUDIT_LOG`).
- **Stdio-Safe Single Event Loop**: All logs route strictly to `stderr` (`show_banner=False`), and `--metrics-port` runs Starlette `/metrics` + `/health` alongside FastMCP inside a single `asyncio` loop.

---

## 30-Second Quickstart (`--mock`)

No lab hardware, SNMP simulator, or root privileges required:

```bash
# 1. Start mock MCP server (stdio)
uvx powerbench-mcp --mock

# 2. Or run mock MCP (streamable-http :9198) + Prometheus /metrics (:9199) together
uvx powerbench-mcp --mock --transport streamable-http --port 9198 --metrics-port 9199
```

Verify the exporter endpoints:

```bash
curl -s http://127.0.0.1:9199/health
# {"status":"UP","service":"powerbench-mcp","mode":"mock","devices":6}

curl -s http://127.0.0.1:9199/metrics | grep '^powerbench_' | head -n 10
```

### MCP Client Configurations

<details>
<summary><strong>Claude Desktop</strong> (<code>claude_desktop_config.json</code>)</summary>

```json
{
  "mcpServers": {
    "powerbench": {
      "command": "uvx",
      "args": ["powerbench-mcp", "--mock"]
    }
  }
}
```

</details>

<details>
<summary><strong>Cursor</strong> (<code>.cursor/mcp.json</code>)</summary>

```json
{
  "mcpServers": {
    "powerbench": {
      "command": "uvx",
      "args": ["powerbench-mcp", "--mock", "--metrics-port", "9199"]
    }
  }
}
```

</details>

<details>
<summary><strong>Antigravity / Streamable HTTP</strong> (<code>mcp_config.json</code>)</summary>

Use `stdio` for local desktop runs or connect to a running `--transport streamable-http` instance:

```json
{
  "mcpServers": {
    "powerbench": {
      "command": "uvx",
      "args": ["powerbench-mcp", "--mock"]
    },
    "powerbench-http": {
      "serverUrl": "http://127.0.0.1:9198/mcp"
    }
  }
}
```

</details>

---

## Interactive `--mock` Fault-Injection Walkthrough

The built-in simulator models a 2-rack facility (`site-dc1`, `rack-a1` 20 kW, `rack-b1` 15 kW) with 6 devices spanning every driver archetype:

| Device ID | Rack | Role (`power_role`) | Driver | Baseline |
|---|---|---|---|---|
| `ups-apc-01` | `rack-a1` | `ups` | `ups_snmp` | `4200 W`, `100%` charge, `2820 s` runtime, `24.5 °C` |
| `pdu-raritan-01` | `rack-a1` | `distribution` | `pdu_smart` | `4180 W`, `L1=6.8 A / L2=6.7 A / L3=6.6 A`, 8 outlets (`on`) |
| `srv-gpu-01` | `rack-a1` | `it_load` | `redfish_bmc` | `2400 W`, `power_cap_watts=4500` (max `6000 W`), `27.0 °C` |
| `sw-nexus-01` | `rack-a1` | `network` | `cisco_switch` | `380 W`, `912.4 kWh`, `28.2 °C`, `320 gCO2e/kWh` |
| `pdu-sentry-01` | `rack-b1` | `distribution` | `pdu_smart` | `2150 W`, `L1=3.5 A / L2=3.4 A / L3=3.4 A`, 8 outlets (`on`) |
| `host-linux-01` | `rack-b1` | `it_load` | `linux_host` | `145 W`, `power_cap_watts=250` (max `300 W`), `39.5 °C` |

### Baseline & All 5 Fault Scenarios

1. **Baseline `get_rack_rollup("rack-a1")`**:
   ```json
   {
     "rack_id": "rack-a1",
     "total_it_watts": 4180.0,
     "total_facility_watts": 5550.4,
     "pue_estimate": 1.3278,
     "phase_amps": { "L1": 6.8, "L2": 6.7, "L3": 6.6 },
     "phase_imbalance_pct": 1.493,
     "max_temp_c": 28.2,
     "ups_runtime_sec": 2820,
     "estimated_co2e_kg_hr": 1.7761
   }
   ```

2. **`inject_fault("ai_gpu_ramp")`** — GPU training surge pushes `srv-gpu-01` to `14800 W` (`36.5 °C`), `rack-a1` IT load climbs from `4180 W` (~4.2 kW) to `18100 W` (~18.1 kW, `90.5%` of 20 kW rating), and `ups-apc-01` runtime drops to `720 s`:
   - Alarms raised: `HIGH_RACK_LOAD`, `AI_WORKLOAD_SURGE`
   - Agent response: `set_power_cap(device_id="srv-gpu-01", watts=3500)` caps GPU draw and records `audit_id`.

3. **`inject_fault("phase_imbalance")`** — Overloads phase `L1` on `pdu-raritan-01` (`L1=28.4 A`, `L2=4.2 A`, `L3=3.9 A`, `total_it_watts=7592.0 W`, `phase_imbalance_pct=133.425%`):
   - Alarms raised: `PHASE_OVERLOAD_L1` (critical >24 A), `PHASE_IMBALANCE` (warning >25%)
   - Agent response: `diagnose_device("pdu-raritan-01")` recommends rebalancing single-phase outlets; `set_pdu_outlet_state("pdu-raritan-01", "1", "off")` sheds `300 W` / `1.44 A` on `L1`.

4. **`inject_fault("mains_failure")`** — Cuts utility input (`0.0 V`) on `ups-apc-01`, switches `ups_output_source="battery"`, drops runtime to `840 s` (decrementing `-30 s` on each subsequent `get_power_telemetry("ups-apc-01")` poll):
   - Alarms raised: `UPS_ON_BATTERY` (critical)
   - Agent response: `set_server_power_state("srv-gpu-01", "graceful_shutdown")` gracefully powers off non-essential compute (`0.0 W`).

5. **`inject_fault("thermal_runaway")`** — Pushes `srv-gpu-01` to `39.4 °C` (crossing 38 °C ASHRAE critical) and `sw-nexus-01` (`35.8 °C`) + `pdu-raritan-01` (`34.2 °C`) past 32 °C warning:
   - Alarms raised: `THERMAL_CRITICAL`, `THERMAL_WARNING`.

6. **`inject_fault("snmp_timeout_fallback")`** — Simulates Raritan HTTPS JSON-RPC timeout with automatic failover to `snmp_v2c_fallback` (`fallback_active=true`, `quality_score=5` `FALLBACK_PROTOCOL`):
   - Alarms raised: `REST_TIMEOUT_SNMP_FALLBACK`.

Call `inject_fault("reset")` (or `"normal"`) at any time to restore baseline state across all 6 devices.

---

## Clean-Room Driver Matrix

| Driver (`driver`) | Protocols & Standards | Key Telemetry & Control |
|---|---|---|
| `ups_snmp` | SNMPv2c/v3 · RFC 1628 `UPS-MIB`, APC `PowerNet-MIB`, Eaton `XUPS-MIB` | Watts, VA, voltage, current, frequency, battery %, remaining seconds, output source, temperature |
| `pdu_smart` | Raritan PDU2 (`HTTPS JSON-RPC` → automatic `PDU2-MIB` SNMP fallback) & ServerTech `Sentry3-MIB` | Total/inlet watts & VA, PF, kWh, 3-phase `L1`/`L2`/`L3` currents, ambient temp/humidity, 1-based outlet `on`/`off`/`cycle` |
| `redfish_bmc` | DMTF Redfish REST (`HTTPS` Basic / `X-Auth-Token`, `ETag` `If-Match`) | Chassis `Power` & `Thermal` (inlet temps, fan RPM, PSUs), `ComputerSystem.Reset`, `PowerLimit.LimitInWatts` capping |
| `cisco_switch` + `carbon` | Cisco NX-API REST (`POST /ins`), `ENTITY-MIB`, `CISCO-ENTITY-FRU-CONTROL-MIB`, `CISCO-ENVMON-MIB`, Electricity Maps v3 API | PSU watts, PSU efficiency/PF, trapezoidal `kWh`, inlet/sensor `temp_c`, live `gCO2e/kWh` & `kgCO2e/hr` with TTL cache |
| `linux_host` | `/sys/class/powercap` (Intel RAPL), `/sys/class/hwmon`, `ipmitool` (`dcmi`, `sdr`, `chassis`) | Cold-start RAPL delta watts, non-root `PermissionError` fallback to `hwmon`/`ipmitool`, RAPL `constraint_0_power_limit_uw` capping |

---

## MCP Tools (All 8 Enabled by Default)

| Tool | Parameters | Description |
|---|---|---|
| `list_devices` | `rack_id?: str`, `device_type?: str` | List facility devices with capabilities, `power_role`, and metadata |
| `get_power_telemetry` | `device_id: str` | Read normalized `TelemetryReading` (watts, phases, temp, CO2e, quality `0–9`, alarms) |
| `get_rack_rollup` | `rack_id: str` | Deduplicated IT/facility watts, PUE estimate, 3-phase imbalance %, max temp, UPS runtime, CO2e |
| `diagnose_device` | `device_id: str` | Connectivity, fallback state, battery health, threshold breaches, remediation steps |
| `set_pdu_outlet_state` | `device_id: str`, `outlet_id: str`, `state: "on" \| "off" \| "cycle"` | Capability-guarded 1-based PDU outlet control (JSONL audited) |
| `set_server_power_state` | `device_id: str`, `action: "on" \| "graceful_shutdown" \| "force_restart"` | Capability-guarded Redfish server reset action (JSONL audited) |
| `set_power_cap` | `device_id: str`, `watts: float` | Capability-guarded Redfish `PowerLimit` or Linux RAPL power cap (JSONL audited) |
| `inject_fault` | `scenario: "normal" \| "reset" \| "mains_failure" \| "phase_imbalance" \| "ai_gpu_ramp" \| "thermal_runaway" \| "snmp_timeout_fallback"` | Deterministic fault injection (`--mock` mode only; denied in live mode) |

---

## CLI Reference

```bash
powerbench-mcp [OPTIONS]
```

| Option | Env Var | Default | Description |
|---|---|---|---|
| `--mock` | — | `false` | Run deterministic 6-device mock simulator with fault injection |
| `--transport` | — | `stdio` | MCP transport: `stdio`, `sse`, `streamable-http`, or `http` |
| `--host` | — | `127.0.0.1` | Bind host for HTTP/SSE MCP transport |
| `--port` | — | `9198` | Bind port for HTTP/SSE MCP transport |
| `--metrics-host` | — | `127.0.0.1` | Bind host for Prometheus `/metrics` & `/health` server |
| `--metrics-port` | — | `None` | Enable Prometheus `/metrics` & `/health` ASGI server on this port |
| `--config` | `POWERBENCH_CONFIG` | `None` | Path to facility YAML/JSON configuration (required in live mode) |
| `--audit-log` | `POWERBENCH_AUDIT_LOG` | `~/.local/state/powerbench-mcp/audit.jsonl` | Path to JSONL control audit log |
| `--poll-interval` | — | `15.0` | Background telemetry poll interval in seconds (live mode) |
| `--version` | — | — | Print version and exit |

---

## Prometheus Metrics & Grafana Sustainability Dashboard

### Exported Gauges (`/metrics`)

- `powerbench_watts{site, rack, device_id, device_type, power_role, sensor, quality}`
- `powerbench_phase_amps{site, rack, device_id, device_type, phase, quality}`
- `powerbench_ups_runtime_seconds{site, rack, device_id, quality}`
- `powerbench_temp_celsius{site, rack, device_id, device_type, sensor, quality}`
- `powerbench_co2e_grams_per_hour{site, rack, device_id, device_type, power_role, quality}`
- `powerbench_data_quality_score{site, rack, device_id}`
- `powerbench_rack_pue_ratio{site, rack}`

### Grafana Dashboard (`dashboards/grafana-sustainability.json`)

Import `dashboards/grafana-sustainability.json` (`uid: "powerbench-sustainability"`, `schemaVersion: 39`, datasource UID `"Prometheus"`) for 9 production panels:

1. **Facility Total Power Draw** (`power_role`-deduplicated Stat)
2. **Rack PUE Estimate** (Gauge per rack)
3. **UPS Remaining Runtime** (Stat with `<900s` critical threshold)
4. **Total Carbon Emissions Rate** (`power_role`-deduplicated gCO2e/hr Stat)
5. **Power Draw by Device Over Time** (Time series)
6. **3-Phase Load Balance (L1 / L2 / L3)** (Time series with 24 A breaker warning)
7. **Thermal Profile & ASHRAE Thresholds** (Time series with 32 °C / 38 °C threshold lines)
8. **CO2e Footprint by Rack & Device** (Time series)
9. **Data Quality Score Matrix (0–9)** (Color-mapped Table with value labels & chronological `Time` sort)

### Live Linux `systemd` & Prometheus Deployment

Reference deployment artifacts are included under [`deploy/`](./deploy/):

- [`deploy/powerbench-mcp.service`](./deploy/powerbench-mcp.service): Hardened native `systemd` unit granting `CAP_DAC_READ_SEARCH` so an unprivileged user can read `/sys/class/powercap/intel-rapl:0/energy_uj` without running the MCP server as `root`.
- [`deploy/prometheus-scrape.yml`](./deploy/prometheus-scrape.yml): Prometheus `scrape_configs` snippet and `service-registry` JSON payload (`solidstate.local:9199`).
- [`configs/facility.example.yaml`](./configs/facility.example.yaml): Complete multi-tier facility configuration template.

---

## Cisco Nexus Dashboard, Intersight MCP & Further Docs

- **[Pairing with Cisco Nexus Dashboard & Intersight MCP](./docs/cisco-nexus-intersight.md)** — Maps all 5 Cisco Nexus Dashboard sustainability metrics and demonstrates closed-loop power capping and UPS load-shedding workflows.
- **[Cisco DevNet Code Exchange Submission Sheet](./docs/devnet-submission.md)** — Ready-to-submit DevNet Code Exchange metadata and verification walkthrough.
- **[Roadmap](./ROADMAP.md)** — Deferred `v1.1+` tracks (RBAC/mTLS governance, Modbus TCP, HVAC physics, MQTT, MTConnect, OTLP, Go/TS ports, NetBox sync, `openg2g`).
- **[Clean-Room Provenance Notice](./NOTICE)** & **[`llms.txt`](./llms.txt)** — Public standards attribution and AI agent quick-reference index.

---

## Development

```bash
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
uv run pytest -v
```
