# Cisco DevNet Code Exchange Submission Sheet (`powerbench-mcp`)

> Ready-to-submit package metadata for **Cisco DevNet Code Exchange** (`https://developer.cisco.com/codeexchange/ai/`).

---

## 1. Submission Metadata

| Field | Value |
|---|---|
| **Project Title** | `powerbench-mcp` — Clean-Room Facility Power, Thermal, Carbon & Fault-Injection MCP Server |
| **Repository URL** | `https://github.com/rbaindourov/powerbench-mcp` |
| **License** | Apache License 2.0 (`Apache-2.0`) |
| **PyPI Package** | `powerbench-mcp` (`uvx powerbench-mcp --mock`) |
| **Primary Language / Runtime** | Python 3.11+ (`FastMCP`, `Pydantic v2`, `pysnmp`, `httpx`, `prometheus-client`, `Typer`) |
| **Categories** | **AI / MCP**, **Data Center**, **Sustainability**, **Observability** |
| **Author** | Robert Baindourov (`rbaindourov@gmail.com`) |

---

## 2. Short Summary (<= 280 characters)

Clean-room Model Context Protocol (MCP) server, Prometheus/Grafana exporter, and `--mock` fault-injection bench unifying UPS, 3-phase PDU, Redfish BMC, Cisco Nexus NX-API/SNMP + Electricity Maps CO2e, and Linux RAPL/hwmon telemetry for AI-DCIM agents.

---

## 3. Detailed Description

Modern AI agents managing data center infrastructure (such as agents connected to Cisco Intersight MCP or Cisco Nexus Dashboard) often lack visibility into **physical facility power, 3-phase breaker headroom, UPS battery autonomy, and real-time carbon intensity**.

**`powerbench-mcp`** solves this in a single, zero-boilerplate Python package (`uvx powerbench-mcp --mock`):

1. **8 FastMCP Tools (Enabled by Default, JSONL Audit Logged)**:
   - Read & Aggregation: `list_devices`, `get_power_telemetry`, `get_rack_rollup`, `diagnose_device`
   - Audited Actuation: `set_pdu_outlet_state`, `set_server_power_state`, `set_power_cap`
   - Deterministic Fault Bench: `inject_fault` (`mains_failure`, `phase_imbalance`, `ai_gpu_ramp`, `thermal_runaway`, `snmp_timeout_fallback`, `reset`)
2. **5 Clean-Room Protocol Drivers**:
   - **UPS (`ups_snmp`)**: RFC 1628 `UPS-MIB`, APC `PowerNet-MIB`, Eaton `XUPS-MIB`
   - **3-Phase Smart PDUs (`pdu_smart`)**: Raritan PDU2 (HTTPS JSON-RPC with automatic `PDU2-MIB` SNMP fallback) & ServerTech Sentry3 (`Sentry3-MIB`)
   - **Servers (`redfish_bmc`)**: DMTF Redfish `Power`, `Thermal`, `ComputerSystem.Reset`, and `ETag`-protected `PowerLimit` capping
   - **Cisco Switches & Carbon (`cisco_switch`, `carbon`)**: Cisco NX-API REST (`show environment power` / `temperature`) + `ENTITY-MIB` / `CISCO-ENTITY-FRU-CONTROL-MIB` / `CISCO-ENVMON-MIB` + trapezoidal `kWh` integration + Electricity Maps v3 `gCO2eq/kWh` enrichment (mapping all 5 Cisco Nexus Dashboard sustainability metrics)
   - **Linux Bare-Metal (`linux_host`)**: Intel RAPL (`/sys/class/powercap`), `/sys/class/hwmon`, and optional `ipmitool` with non-root `PermissionError` resilience
3. **Zero-Double-Counting 4-Tier Topology (`Site -> Rack -> Device -> SubComponent`)**:
   - Explicit `power_role` (`distribution`, `it_load`, `network`, `ups`) prevents summing a UPS + upstream PDU + downstream server in the same rack rollup.
   - Canonical `0–9` `DataQuality` classification (`LIVE_DIRECT=9`, `FALLBACK_PROTOCOL=5`, `CACHED_STALE=2`, `SIMULATED=1`, `UNAVAILABLE=0`).
4. **Prometheus `/metrics` + Grafana Sustainability Dashboard**:
   - Single-loop Starlette ASGI exporter (`--metrics-port 9199`) with stale-label eviction and `<10ms` scrape latency.
   - Ready-to-import 9-panel Grafana dashboard (`dashboards/grafana-sustainability.json`, UID `powerbench-sustainability`).

---

## 4. Clean-Room Provenance Statement

Every module, OID constant, REST adapter, schema, simulator state machine, and test fixture in `powerbench-mcp` is an original clean-room implementation authored strictly from public IETF RFCs (`RFC 1628`, `RFC 4133`), DMTF Redfish specifications (`DSP0266`), public vendor MIB definitions, Linux kernel `sysfs` ABI documentation, and public Electricity Maps v3 API docs, shipped with an explicit `NOTICE` file under `Apache-2.0`.

---

## 5. Architecture & Quickstart for Reviewers

```text
AI Agent (Claude / Cursor / Antigravity / Intersight MCP)
        │  MCP (stdio | sse | streamable-http)
        ▼
  FastMCP Server (8 Tools + JSONL AuditLogger)
        │
        ▼
  TelemetryEngine (4-Tier Rollup, PUE, CO2e, Quality 0-9)
   ├── MockFacilitySimulator (--mock: 6 devices, 5 fault scenarios)
   └── Live Drivers (ups_snmp | pdu_smart | redfish_bmc | cisco_switch+carbon | linux_host)
        │
        ▼
  Prometheus /metrics (:9199) ──► Grafana Dashboard (powerbench-sustainability)
```

### 30-Second Reviewer Quickstart (Zero Hardware Needed)

```bash
# 1. Start mock MCP + Prometheus exporter
uvx powerbench-mcp --mock --transport streamable-http --port 9198 --metrics-port 9199

# 2. Verify health & Prometheus exposition
curl -s http://127.0.0.1:9199/health
curl -s http://127.0.0.1:9199/metrics | grep '^powerbench_' | head -n 20
```

---

## 6. Demo & Screenshot Checklist for Portal Upload

- [ ] **Screenshot 1**: AI agent running `list_devices`, `get_rack_rollup("rack-a1")`, and `inject_fault("ai_gpu_ramp")` showing Rack A1 climbing from `4180 W` to `18100 W`, followed by `set_power_cap("srv-gpu-01", 3500)`.
- [ ] **Screenshot 2**: Grafana `powerbench-sustainability` dashboard (`dashboards/grafana-sustainability.json`) displaying deduplicated Facility Total Power Draw, Rack PUE Estimate, UPS Remaining Runtime, 3-Phase L1/L2/L3 currents, ASHRAE 32°C / 38°C thermal thresholds, CO2e/hr, and Data Quality Matrix.
- [ ] **Screenshot 3**: `inject_fault("snmp_timeout_fallback")` transitioning `pdu-raritan-01` from primary REST to `snmp_v2c_fallback` (`quality_score=5`) in both MCP diagnostics and the Grafana Data Quality Matrix.
- [ ] **Companion Guide Link**: `docs/cisco-nexus-intersight.md` (Cisco Nexus Dashboard + Intersight MCP integration).
