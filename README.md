# ColdGuard

ColdGuard is a predictive cold-chain monitoring and control system built on an
ESP32-S3 bench device. It measures chamber and equipment conditions, records
them in a PostgreSQL Digital Twin, reconciles requested and applied state, and
shows live telemetry, door state, electrical measurements and an experimental
+60-second temperature forecast in an authenticated dashboard. Supervised
cooling control is available behind explicit operator authority; the shipped
default is inert and shadow-only.

The submitted prototype was demonstrated on hardware. This repository contains
the consolidated software product: firmware, gateway, backend, control policy,
models and verification tooling, with historical development dossiers archived
out of the tree and reachable through pinned revisions.

## Implemented features

- **Sensing and telemetry** — four DS18B20 channels with as-built ROM roles
  (chamber center, TEC hot side, chamber bottom, chamber near door), BME280
  environment sensing, MC-38 door input, and PZEM-017 DC electrical
  measurement over RS-485.
- **Actuation and protection** — IBT-2 driver with paired enables and PWM TEC
  control, hot-side thermal protection, and applied-state reporting: the
  device reports what it actually drives, not what was requested.
- **Serial gateway** — USB identity binding (VID/PID + serial), device-session
  reconciliation and fencing, and translation between the serial wire format
  and MQTT.
- **Backend and Digital Twin** — MQTT ingestion, command audit and
  acknowledgment, PostgreSQL/TimescaleDB storage, and a Digital Twin that
  separates requested state from device-attested applied state.
- **Authenticated dashboard** — live stream, history, door latency and
  forecast views; operator actions require distinct bearer tokens (setpoint,
  ARM intent, fault clear).
- **Reactive control policy** — hysteresis-based safety policy with shadow
  decisions and control arbitration.
- **Supervised AI cooling** — the Temp60 forecast model can drive TEC output
  only in explicitly selected supervised active mode, subject to a supervisor
  grant, operator ARM intent, a fresh device session and a continuously
  renewed AI lease.
- **Dataset export and research replay** — frozen export contracts, recorded
  run identities and a verifier that replays the frozen research package.

## System architecture

Telemetry and acknowledgments flow from the firmware through the gateway into
the MQTT broker and the backend. The Digital Twin stores both requested and
applied state. The dashboard reads live frames and reconciled state.
Authorized commands travel back through the gateway, which enforces session
and operating-profile constraints before forwarding them to the firmware.
On loss of valid AI lease renewals the firmware returns the TEC output to OFF.

```mermaid
flowchart LR
    FW["ESP32-S3 firmware<br/>sensors - TEC actuation - leases"]
    GW["Serial gateway<br/>USB identity - session fencing"]
    MQ["Mosquitto MQTT broker<br/>authenticated roles"]
    BE["Backend<br/>ingest - audit - acknowledgment"]
    DB[("PostgreSQL / TimescaleDB<br/>Digital Twin")]
    DASH["Dashboard<br/>authenticated operator API"]
    POL["Control policy<br/>reactive + shadow decisions"]
    AI["Supervised AI controller<br/>Temp60 +60 s forecast"]
    FW -- "telemetry" --> GW
    GW -- "publish" --> MQ
    MQ -- "device data" --> BE
    BE -- "store" --> DB
    MQ -- "live frames" --> DASH
    BE -- "reconciled state" --> DASH
    DASH -- "setpoint - ARM - CLEAR" --> GW
    GW -- "authorized commands" --> FW
    FW -- "ACK / applied state" --> GW
    POL -. "shadow decisions" .-> DASH
    AI -. "leased supervised commands" .-> GW
```

## Hardware and technology stack

| Layer | Technology |
| --- | --- |
| Microcontroller | ESP32-S3 (ESP-IDF v6.1, target `esp32s3`) |
| Temperature sensing | 4× DS18B20 (one-wire, ROM-bound roles) |
| Environment sensing | BME280 |
| Door input | MC-38 magnetic contact |
| Electrical measurement | PZEM-017 via RS-485 |
| Actuation | IBT-2 driver: `R_EN` GPIO6, `L_EN` GPIO10, `RPWM` GPIO5 (1000 Hz), `LPWM` tied to GND |
| Host runtime | Python 3.12, FastAPI/uvicorn, SQLAlchemy + Alembic, paho MQTT, pyserial |
| Data and broker | TimescaleDB (PostgreSQL 16) and Mosquitto 2.1 with per-role credentials and ACL |
| Modeling | XGBoost (`xgboost-cpu`), frozen feature schemas |
| Verification | pytest suites, firmware contract checkers, pinned historical replay, repository hygiene gate |

The as-built wiring authority is
[docs/hardware-wiring.docx](docs/hardware-wiring.docx)
(SHA-256 `7287bd731b847b9bc989ee88c2e61634dee5fb86442000dc893e2e65ce6d2205`).

## Safety, authority and correctness mechanisms

- **Safe defaults** — runtime starts in `SAFE_SHADOW` with the TEC200
  profile; the committed product firmware keeps the TEC output disabled.
- **Supervised active operation** — `SUPERVISED_ACTIVE` with TEC1000 is
  explicitly selected, needs a matching commissioning image, a fresh
  authenticated device session, a supervisor grant and a separate operator ARM
  intent; every command is boot-scoped with correlated acknowledgment.
- **Lease safety** — supervised AI output is valid only while the AI lease is
  renewed; on lease loss the firmware returns the TEC output to OFF.
- **Recovery** — Safe OFF, operator CLEAR and authenticated recovery paths
  are first-class runtime commands.
- **Command truth** — requested state and device-attested applied state are
  recorded separately; the dashboard shows the reconciliation.
- **Configuration preflight** — the documented native route verifies the
  explicit owned loopback database binding, including worker configuration
  correspondence, before any network access.

See [runtime operation](docs/runtime-operation.md) for the full operating,
supervision and recovery procedures.

## AI models and research scope

| Model | Location | Scope |
| --- | --- | --- |
| Temp60 forecast | [ml/models/temperature-forecast-60s-demo](ml/models/temperature-forecast-60s-demo/) | 16-feature, +60 s temperature-delta regressor, `EXPERIMENTAL_DEMO_ONLY`; model SHA-256 `229374b60aab4c82d7cea075b33d0a24cf69c55c362d98ceffbf23de547b8232` |
| Synthetic risk research | [ml/models/synthetic-risk-research](ml/models/synthetic-risk-research/) | 28-feature synthetic risk artifact, research identity kept separate from the product forecast |

Temp60 provenance records 18 captures, 9,293 frames and eight source boots,
with the fifteen frozen training sources retained under `training-sources/`.
The persistence baseline outperformed the model on the recorded holdout —
that conclusion is preserved as recorded; no forecast superiority is claimed.
Scientific evaluation requires locked data splits, a persistence baseline and
comparable independent runs, as recorded in the frozen research contracts.

## Repository structure

```text
backend/     serial gateway, runtime launchers, backend library and tests
control/     reactive safety policy library and tests
firmware/    ESP32-S3 firmware, contract checkers, supervised-demo commissioning source
infra/       Compose providers, broker ACL, credential provisioning
ml/          coldguard_ml library, models, frozen fixtures, research replay
ci/          full-tree repository hygiene gate
docs/        runtime operation, product verification, as-built wiring
evidence/    frozen research contracts (pinned historical inputs)
```

## Prerequisites

- Git, Python 3.12 with `uv` (or pip), and Docker for the disposable providers.
- ESP-IDF v6.1 container image to build the firmware; nothing here flashes
  hardware or opens a serial port.
- One USB-serial bench device (bound by VID/PID and serial number) for full
  gateway operation; the software-only mode needs no device.

## Configuration and credential provisioning

Per-checkout credentials are never committed. Copy
[infra/.env.example](infra/.env.example) to an untracked `infra/.env` with
unique passwords, provision the broker roles, and set the operator tokens:

```bash
bash infra/mosquitto/provision-dev.sh    # device-coldguard-001, backend-ingest, backend-command
```

The broker ACL grants each principal only its own topics. Operators hold
distinct bearer tokens (`CG_OPERATOR_TOKEN`, `CG_ARM_OPERATOR_TOKEN`,
`CG_CLEAR_OPERATOR_TOKEN`); an unprovisioned route refuses writes. Full
details: [runtime operation](docs/runtime-operation.md).

## Quick start

```bash
pip install -e "./backend[test,gateway,inference]" -e "./control[test]" -e "./ml[test]" "xgboost-cpu"
docker compose -f infra/compose.yaml up -d --wait postgres mosquitto

export DATABASE_URL="postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/coldguard"
cd backend
python -m alembic -c alembic.ini upgrade head
python -m integration.launch_runtime setup
python -m integration.launch_runtime start --no-gateway   # software-only stack
python -m integration.launch_runtime status               # all services LISTENING
python -m integration.launch_runtime stop                 # controlled shutdown
```

The dashboard is served at [127.0.0.1:8090](http://127.0.0.1:8090/). Start with
the gateway instead of `--no-gateway` when the bench device is connected; the
start completes after the gateway publishes a fresh authenticated session.
The runtime keeps its state under `runtime/controller/` in the checkout.

## Demonstration workflow

1. Provision credentials and start the disposable providers (above).
2. Start the runtime (`start` with device, or `--no-gateway` software-only).
3. Watch the dashboard: live frames, door latency, forecast view.
4. For supervised active cooling, follow
   [supervised active AI](docs/runtime-operation.md#supervised-active-ai):
   select `SUPERVISED_ACTIVE`, provision the supervisor grant, ARM with the
   operator token, and observe leased, acknowledged commands.
5. Stop with `stop` (Safe OFF first, then services); stop the providers last.

## Verification

Run without hardware:

```bash
py firmware/tools/run_all_checks.py   # tool suite, five static contract layers, pinned dossier replay
py ci/hygiene_guard.py               # full-tree repository hygiene gate
pip install -e "./backend[test,gateway,inference]" -e "./control[test]" -e "./ml[test]" "xgboost-cpu"
cd backend && python -m pytest -q    # control: cd control && python -m pytest -q
cd ../ml && python -m pytest -q      # frozen research replay: see below
cd ml && python scripts/replay_research_evidence.py --test --out "$REPLAY_OUTPUT"
```

Verified results for this consolidated tree:

| Check | Result |
| --- | --- |
| Firmware host checks | 7/7 pass (tool suite, static contract layers, pinned dossier replay) |
| ESP-IDF builds | product image builds in CI (`espressif/idf:v6.1`); TEC200 and TEC1000 profile images were built and hash-recorded in offline qualification |
| Backend suite | 1,043 passed / 386 skipped (provider-dependent tests skip honestly) |
| Control suite | 761 passed |
| ML suite | 1,523 passed |
| Frozen research replay | 88 VERIFIED, 0 violations, 51 tests passed |
| Repository hygiene gate | 0 violations across the full tracked tree |
| Clean-room reproducibility | fresh clone, isolated environment: provisioning, migration, startup, status, controlled shutdown, model hashes and fake-device integration all verified |

The earlier broad qualification result (2,741 passed / 12 failed / 4 skipped
with its documented environment-specific reruns) is recorded in
[product verification](docs/product-verification.md), which also distinguishes
historical from newly executed qualification.

## Scientific data and provenance

- Frozen fixtures and export contracts live under `ml/tests/fixtures/`; the
  Temp60 training sources under
  `ml/models/temperature-forecast-60s-demo/training-sources/`.
- The frozen research package replays against pinned inputs and three contract
  snapshots (`ml/scripts/replay_research_evidence.py`).
- Historical development dossiers were archived out of the product tree; every
  citation in the product resolves either at the immutable revision
  [`15026bb`](https://github.com/minhqng/predictive-cold-chain-aiot/tree/15026bb72f870a9fe0d5e5e9086cffdaf86d8786)
  or through the pinned dossier replay
  (`firmware/tools/replay_dossier_validation.py`). Normal product installation
  and runtime do not depend on any archive.
- No historical manifest was altered to hide missing files, and no model was
  retrained or modified for this release.

## Team contributions

The ColdGuard system was built and integrated by the project team — giaback,
Khahn_nh, vitquaybarking, Minh Quang Nguyen, scooby-dooby-doo-w and minhqng —
across the full recorded history of this repository. This consolidated release
preserves every contributor's commits and ancestry unchanged.

## Known limitations and release information

- The submitted prototype was demonstrated on hardware; physical revalidation
  of the consolidated images remains open because the submitted hardware is
  unavailable. Image hashes identify software build outputs, not physical
  acceptance.
- Temp60 is `EXPERIMENTAL_DEMO_ONLY`; the supervised TEC1000 operating
  envelope requires owner approval before active product use.
- The persistence baseline outperformed the forecast model on the recorded
  holdout; that result is preserved.
- No cold-performance, freeze, COP or electrical-effectiveness claim is made
  beyond the recorded evidence.
- Firmware profile limits and commissioning gates are documented in
  [runtime operation](docs/runtime-operation.md) and
  [supervised-demo](firmware/commissioning/supervised-demo/README.md).
