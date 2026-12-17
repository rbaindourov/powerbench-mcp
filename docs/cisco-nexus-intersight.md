# Pairing `powerbench-mcp` with Cisco Nexus Dashboard & Cisco Intersight MCP

> **Closed-Loop AI-DCIM Architecture**: Combine **Cisco Nexus Dashboard** fabric sustainability analytics and **Cisco Intersight MCP Server** compute lifecycle control with **`powerbench-mcp`** upstream facility power, 3-phase PDU, UPS battery autonomy, Redfish BMC power capping, and Linux host RAPL/hwmon telemetry.

---

## 1. Why Pair Facility Power with Fabric & Compute MCP?

AI training clusters and high-density leaf-spine fabrics couple electrical, thermal, and workload planes tightly:

- **Cisco Intersight MCP Server** exposes Cisco UCS compute inventory, server profiles, HCL checks, and firmware/policy orchestration.
- **Cisco Nexus Dashboard** monitors fabric-level sustainability across Nexus 9000 switches.
- **`powerbench-mcp`** closes the **physical power & thermal loop** beneath and upstream of the network and compute layers:
  - **Upstream Utility & UPS Autonomy**: RFC 1628 `UPS-MIB`, APC `PowerNet-MIB`, Eaton `XUPS-MIB` (battery charge %, seconds remaining, mains loss detection).
  - **3-Phase Rack Distribution**: Raritan PDU2 (`HTTPS JSON-RPC` with automatic `PDU2-MIB` SNMP fallback) and ServerTech Sentry3 (`Sentry3-MIB`) per-phase amperage (`L1`/`L2`/`L3`), imbalance detection, and 1-based outlet switching.
  - **Switch & Carbon Layer**: Cisco Nexus NX-API REST (`show environment power`, `show environment temperature`) + `ENTITY-MIB` / `CISCO-ENTITY-FRU-CONTROL-MIB` / `CISCO-ENVMON-MIB` + live **Electricity Maps v3** grid carbon intensity (`gCO2eq/kWh`) and `kgCO2e/hr` emissions.
  - **Out-of-Band & Host Power Capping**: DMTF Redfish BMC (`/redfish/v1/Chassis/.../Power` with `ETag` optimistic concurrency) and Linux Intel RAPL (`/sys/class/powercap`) + `hwmon` + `ipmitool`.

---

## 2. Mapping All 5 Cisco Nexus Dashboard Sustainability Metrics

Cisco Nexus Dashboard surfaces five core sustainability telemetry pillars across NX-OS fabrics. `powerbench-mcp` normalizes every one of these metrics into its Pydantic v2 `TelemetryReading` schema and Prometheus `/metrics` exposition:

| # | Cisco Nexus Dashboard Sustainability Metric | `powerbench-mcp` `TelemetryReading` Field(s) | `cisco_switch.py` Acquisition & Normalization | Prometheus Gauge (`/metrics`) |
|---|---|---|---|---|
| **1** | **Power Draw** (W) | `watts`, `subcomponents[*].watts` | NX-API `show environment power` (`TABLE_psinfo.ROW_psinfo.actual_out` / `watts` / `power_summary.tot_pow_out_actual_draw`), or SNMP `cefcFRUTotalDrawnCurrent * scale * voltage` parsed from `cefcPowerUnits` (e.g., `"CentiAmps @ 12V"`). | `powerbench_watts{sensor="total", power_role="network"}` |
| **2** | **Energy Consumption** (kWh) | `kwh` | Cumulative kWh when provided, or continuous trapezoidal interval integration per `device_id` (`delta_kwh = ((prev_w + curr_w) / 2 / 1000) * (dt_sec / 3600)`). | Exposed via `TelemetryReading.kwh` & `get_power_telemetry` |
| **3** | **Temperature** (°C) | `temp_c`, `subcomponents[*].temp_c` | NX-API `show environment temperature` (`TABLE_tempinfo.ROW_tempinfo.curtemp`) or SNMP `CISCO-ENVMON-MIB` (`ciscoEnvMonTemperatureStatusValue`), preferring `inlet`/`intake` sensors for top-level `temp_c`. | `powerbench_temp_celsius{sensor="ambient"}` |
| **4** | **Carbon Footprint** (gCO2e/kWh & kgCO2e/hr) | `carbon_intensity_gco2_kwh`, `estimated_co2e_kg_hr` | `ElectricityMapsClient` (`GET /v3/carbon-intensity/latest?zone=...` with TTL cache and graceful `default_carbon_intensity_gco2_kwh` fallback). Computes `(watts / 1000) * intensity / 1000`. | `powerbench_co2e_grams_per_hour` |
| **5** | **Power Efficiency** (PF / PUE) | `power_factor`, `RackRollup.pue_estimate` | NX-API PSU output/input ratio (`actual_out / actual_input`, clamped `0.0..1.0`) or configured nominal PF (`0.95`), plus rack PUE calculation `1.0 + cooling_overhead_ratio + (site_overhead_share / total_it_watts)`. | `powerbench_rack_pue_ratio` |

---

## 3. Sample `facility.yaml` Configuration for a Cisco Nexus + Compute Rack

```yaml
site:
  site_id: "site-dc1"
  name: "AI Pod West"
  region_zone: "US-CAL-CISO"
  facility_overhead_watts: 400.0
  default_carbon_intensity_gco2_kwh: 320.0

racks:
  - rack_id: "rack-a1"
    site_id: "site-dc1"
    name: "Rack A1 (Nexus Leaf + GPU Compute)"
    row: "A"
    rated_kw: 20.0
    cooling_overhead_ratio: 0.28

devices:
  - device_id: "sw-nexus-01"
    site_id: "site-dc1"
    rack_id: "rack-a1"
    name: "Cisco Nexus 93180YC-FX3"
    device_type: "switch"
    driver: "cisco_switch"
    vendor: "cisco"
    model: "N9K-C93180YC-FX3"
    host: "nexus-a1.example.local"
    power_role: "network"
    rated_watts: 1100.0
    capabilities: ["measure_power", "thermal", "carbon_aware"]
    metadata:
      nxapi_url: "https://nexus-a1.example.local/ins"
      username: "nxapi-ro"
      password: "CHANGE_ME"
      verify_tls: true
      nominal_voltage: 12.0
      electricity_maps_zone: "US-CAL-CISO"
      # Optional SNMPv2c/v3 fallback when NX-API is unreachable:
      snmp_version: "2c"
      snmp_port: 161
      snmp_community: "public"

carbon:
  electricity_maps_api_key: null   # or export ELECTRICITY_MAPS_API_KEY
  zone: "US-CAL-CISO"
  cache_ttl_sec: 900
```

> **Zero Double-Counting Guarantee**: Notice `sw-nexus-01` has `power_role: "network"`, `pdu-raritan-01` has `power_role: "distribution"`, `srv-gpu-01` has `power_role: "it_load"`, and `ups-apc-01` has `power_role: "ups"`. When `get_rack_rollup("rack-a1")` runs:
> 1. If one or more `distribution` PDUs report wattage, `total_it_watts` equals the PDU sum.
> 2. If no PDU is present, `total_it_watts` sums `it_load` + `network` devices directly.
> 3. `ups` devices are **never** added to `total_it_watts`; they supply battery autonomy and utility loss alarms.

---

## 4. Closed-Loop AgenticOps Workflows (Nexus + Intersight MCP + `powerbench-mcp`)

Configure your AI agent (Claude Desktop, Cursor, or Antigravity) with both **Cisco Intersight MCP Server** and **`powerbench-mcp`**:

### Workflow A: Grid Carbon Surge & Dynamic GPU Power Capping
1. **Detect**: `powerbench-mcp` polls `sw-nexus-01` and `rack-a1` (`get_rack_rollup("rack-a1")`), observing grid carbon intensity spike (`carbon_intensity_gco2_kwh`) and rack load approaching `rated_kw`.
2. **Correlate**: The AI agent queries Cisco Intersight MCP for active non-urgent batch training profiles in `rack-a1`.
3. **Actuation (Audited)**: The agent invokes `set_power_cap(device_id="srv-gpu-01", watts=3500)` via Redfish BMC (or RAPL on bare-metal Linux hosts). Every write operation records an immutable UUID-linked entry in `audit.jsonl`.
4. **Verify**: The next `get_rack_rollup("rack-a1")` and Prometheus scrape (`powerbench_watts`, `powerbench_co2e_grams_per_hour`) confirm reduced kW and gCO2e/hr.

### Workflow B: UPS Mains Failure -> Graceful Load Shedding
1. **Simulate or Observe**: In `--mock` mode (`inject_fault("mains_failure")`) or live RFC 1628 SNMP polling, `ups-apc-01` emits `UPS_ON_BATTERY` with `battery_runtime_sec < 900`.
2. **Triage**: `diagnose_device("ups-apc-01")` confirms `battery_health="critical"` and recommends shedding non-critical loads.
3. **Coordinate**: The agent inspects Intersight service profiles to identify dev/staging nodes, executes `set_server_power_state(device_id="srv-gpu-01", action="graceful_shutdown")` via Redfish, and sheds non-essential outlets via `set_pdu_outlet_state(device_id="pdu-raritan-01", outlet_id="4", state="off")`.

### Workflow C: Thermal Runaway & 3-Phase Breaker Imbalance
1. **Detect**: `powerbench_temp_celsius` crosses ASHRAE `32°C` warning / `38°C` critical thresholds, or `get_rack_rollup("rack-a1")` flags `PHASE_OVERLOAD_L1` (`28.4 A` > `24.0 A` 80% derating) and `phase_imbalance_pct > 130%`.
2. **Diagnose**: `diagnose_device("sw-nexus-01")` and `diagnose_device("pdu-raritan-01")` surface switch intake temperature (`35.8°C`), PDU ambient (`34.2°C`), and phase-to-outlet recommendations.
3. **Verify**: Grafana dashboard `powerbench-sustainability` highlights the exact phase (`L1`) and sensor breaching threshold lines in real time.

---

## 5. Verifying End-to-End Without Hardware

You can test the full Cisco Nexus + Redfish + PDU + UPS + Prometheus + Grafana loop in 30 seconds using the deterministic `--mock` test bench:

```bash
uvx powerbench-mcp --mock --transport streamable-http --port 9198 --metrics-port 9199
```

- **MCP endpoint**: `http://127.0.0.1:9198/mcp`
- **Prometheus metrics**: `http://127.0.0.1:9199/metrics`
- **Health endpoint**: `http://127.0.0.1:9199/health`
- **Grafana dashboard**: Import `dashboards/grafana-sustainability.json` (`uid: powerbench-sustainability`).
