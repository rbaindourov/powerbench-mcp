# `powerbench-mcp` Roadmap

Every design branch deferred from `v0.1.0` (`v1`) is tracked here across four strategic tracks for `v1.1+`, enterprise packs, and companion ecosystem projects.

---

## 1. Security & Enterprise Governance

- [ ] **Read-Only Default & RBAC Gate Mode (`--read-only` / `--enable-control`)**: Add explicit opt-in flag, dry-run execution plans, human-in-the-loop approval tokens, and per-device RBAC allowlists for strict Cisco DevNet and enterprise AgenticOps deployments.
- [ ] **mTLS / OAuth2 SSE Transport**: Secure remote MCP server transport for multi-tenant or centralized NOC deployments.
- [ ] **Policy Engine / Autonomy Dial**: Configurable wattage-cap guardrails and blast-radius limits (preventing an AI agent from cycling critical PDUs or redundant feeds simultaneously).

---

## 2. Industrial, HVAC & IoT Protocol Expansion

- [ ] **Modbus TCP Driver (`pymodbus`)**: Sub-meters, CRAC/CRAH cooling units, generators, and transfer switches (FC1–FC23).
- [ ] **HVAC & Chilled-Water Physics Module**: Doppler/chilled-water cooling calculations (refrigeration tons, BTU/h, kWr) and industrial gas density/mass-flow conversions.
- [ ] **MQTT Environmental & Edge Sensor Driver**: Subscribe to broker topics for rack temperature, humidity, luminosity, and presence sensors.
- [ ] **MTConnect XML Driver**: Industrial CNC / factory floor energy and utilization telemetry (`/current` XML normalization).
- [ ] **OpenZWave / Smart Plug Driver**: Edge/lab smart plug power monitoring and switching support.
- [ ] **Legacy / Niche Hardware Packs**: GE/Lucent DC rectifier plants, HP BladeSystem / IBM IMM / AIX HMC, Alcatel OmniSwitch, ServersCheck dry contacts/relays, Panduit/SynapSense.
- [ ] **OpenTelemetry (OTLP) + InfluxDB / TIG Stack Exporter**: Native OTLP metrics export alongside Prometheus.

---

## 3. Ecosystem & Platform Packaging

- [ ] **TypeScript / Node.js Port (`npx powerbench-mcp`)**: Companion TS/Node implementation using `@modelcontextprotocol/sdk` for JS-first teams.
- [ ] **Go Single-Binary Edge Collector**: Ultra-low-RAM static binary for constrained edge gateways and high-frequency polling.
- [ ] **Standalone Hardware Simulator Repo / Container Pack (`powerbench-sim`)**: Extract the mock engine into a dedicated `snmpsim` + Redfish + Modbus Docker Compose / systemd CI suite for third-party DCIM/Telegraf/NetBox testing.
- [ ] **NetBox DCIM & Webhook Bi-Directional Sync**: Pull rack/device inventory from NetBox and push live power utilization and alerts back.
- [ ] **AI Grid-Interaction Integration (`openg2g` / NVIDIA DCGM)**: Replay GPU cluster power traces alongside PDU/UPS telemetry for AI rack power-capping simulations.

---

## 4. Commercial / SaaS / Consulting Funnel

- [ ] **Full-Stack Multi-Tenant Web SaaS Dashboard**: Next.js + collector backend + multi-tenant time-series DB for hosted ESG reporting, carbon-aware scheduling, and PUE forecasting.
- [ ] **Enterprise Commercial Plugin Pack**: Proprietary/custom vendor MIB packs, automated ESG/CSRD audit PDF reports, and SSO/RBAC.
- [ ] **Incident / Alerting Integrations**: PagerDuty, ServiceNow, Slack, and webhook incident triggers.
- [ ] **Consulting Offer Page**: Position custom MIB/driver engineering, Cisco Nexus Sustainability + facility PDU integration, and AI-DCIM AgenticOps pilots.
