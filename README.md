# ColdGuard

ColdGuard is a predictive cold-chain monitoring and control system for the team’s ESP32-S3 bench. It measures chamber and equipment conditions, records them in a PostgreSQL Digital Twin, and shows live telemetry, applied cooling and an experimental +60-second temperature forecast in the dashboard.

The runtime defaults to `SAFE_SHADOW` with the TEC200 profile selected. The default product firmware keeps the TEC output disabled. Supervised active AI requires explicit mode selection, a matching TEC1000 commissioning image, a fresh device session, a supervisor grant and a separate authenticated operator ARM intent.

## System

| Component | Responsibility |
| --- | --- |
| [Firmware](firmware/) | Temperature, door and electrical sensing, serial telemetry, applied state and TEC protection |
| [Gateway and runtime](backend/integration/) | USB identity, device-session reconciliation, MQTT translation, authenticated dashboard and supervised operation |
| [Backend](backend/src/coldguard_backend/) | MQTT ingestion, command audit and acknowledgment, PostgreSQL storage and Digital Twin |
| [Control policy](control/) | Reactive safety policy, shadow decisions and control arbitration |
| [Forecast and research](ml/) | Versioned inference artifacts, validation data and experimental analyses |
| [Infrastructure](infra/) | Authenticated single-device MQTT and PostgreSQL deployment configuration |

Telemetry and acknowledgments flow from firmware through the gateway to the backend. The Digital Twin separates requested state from device-reported applied state. The dashboard shows reconciled state. Authorized commands travel back through the gateway, which enforces session and operating-profile constraints before forwarding them to firmware. On loss of valid AI lease renewals, firmware returns the TEC output to OFF.

## Run and verify

- [Installation, configuration and runtime operation](docs/runtime-operation.md)
- [Safety and commissioning limits](docs/runtime-operation.md#firmware-profiles-and-safety)
- [As-built hardware wiring](docs/hardware-wiring.docx)
- [Models, verification and research evidence](docs/product-verification.md)
- [Gateway command and session contract](backend/integration/gateway_downlink.py)

The submitted prototype was demonstrated on hardware. The consolidated runtime and firmware have software and build evidence. Physical revalidation remains open because the submitted hardware is unavailable. The Temp60 artifact and supervised TEC1000 operating envelope require owner approval before active product use.

## Verify the software

Host checks (firmware tools suite, five static contract layers, pinned dossier
replay) run without hardware:

```bash
py firmware/tools/run_all_checks.py
py ci/hygiene_guard.py            # full-tree repository hygiene gate
```

Backend, control and ML suites run per package:

```bash
pip install -e "./backend[test,gateway,inference]" -e "./control[test]" -e "./ml[test]" "xgboost-cpu"
cd backend && python -m pytest -q    # control: cd control && python -m pytest -q
cd ../ml && python -m pytest -q       # frozen research replay: python scripts/replay_research_evidence.py
```

Provider-dependent suites (PostgreSQL/TimescaleDB, Mosquitto, serial) skip
themselves honestly when the disposable providers are absent. CI runs the
ESP-IDF container build, the host checks, the hygiene gate and the three
Python suites on every change.

## Models and evidence

- [Temp60](ml/models/temperature-forecast-60s-demo/) — experimental +60 s
  temperature-delta regressor (`EXPERIMENTAL_DEMO_ONLY`), with its feature
  schema, provenance and the fifteen frozen training sources under
  `training-sources/`.
- [Synthetic risk research model](ml/models/synthetic-risk-research/) — the
  28-feature synthetic risk artifact, kept separate from Temp60.
- Historical development dossiers and weekly evidence were archived out of
  the product tree; every citation resolves at the immutable revision
  `15026bb` or through the two pinned replay mechanisms documented in
  [product verification](docs/product-verification.md).
