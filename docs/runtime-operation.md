# Install and operate ColdGuard

Use Windows for the integrated USB runtime, Python 3.12 with uv, Git Bash and
Docker Compose. Use an owned checkout and owned local providers. Check the
Compose loopback ports before startup. See the [backend rehearsal runbook](../backend/RUNBOOK.md)
for the digital-only Compose and native routes.

## Configure PostgreSQL and MQTT

Provide distinct, randomly generated passwords through the process environment.
Use [the environment template](../infra/.env.example) for names and non-secret
defaults. Provision `POSTGRES_PASSWORD`, `MOSQUITTO_DEVICE_PASSWORD`,
`MOSQUITTO_BACKEND_PASSWORD` and `MOSQUITTO_COMMAND_PASSWORD` in the shell
running these commands. Git Bash inherits variables exported by its caller.
Run provisioning once from a fresh owned checkout. It replaces the local
`infra/mosquitto/passwd` file. Keep that file and credential values private.

```bash
set -euo pipefail
bash infra/mosquitto/provision-dev.sh
docker compose -f infra/compose.yaml up -d --wait --wait-timeout 60 postgres mosquitto
```

The Compose broker binds to loopback and requires a login. The
[ACL](../infra/mosquitto/acl.conf) defines these roles for `coldguard-001`.

| Principal | Runtime owner and permission |
| --- | --- |
| `device-coldguard-001` | Gateway publishes device data and subscribes to commands |
| `backend-ingest` | Backend consumers and dashboard read device data |
| `backend-command` | Safe OFF and supervised controller publish commands |

The isolated Compose route uses plain MQTT. See the [TLS configuration](../infra/mosquitto/mosquitto-tls.conf)
for a separately provisioned TLS broker.

Set `DATABASE_URL` to a SQLAlchemy PostgreSQL URL using your provisioned
database credentials. URL-encode password characters that are reserved in
URLs and use the `postgresql+psycopg` driver. This URL supplies the integrated
backend, ingest workers and Alembic.

Compose publishes PostgreSQL on 5432 and Mosquitto on 1883. Set the following
in the same shell that launches the runtime so its provider checks match the
Compose ports. The host and port inside `DATABASE_URL` must identify this
same PostgreSQL instance.

```bash
export COLDGUARD_POSTGRES_PORT=5432
export COLDGUARD_BROKER_PORT=1883
```

The runtime uses environment overrides, then the selected
[JSON configuration](../backend/integration/runtime-config.example.json),
then built-in defaults. Set `COLDGUARD_RUNTIME_CONFIG` to select a JSON file,
or place a local `runtime-config.json` in the repository root. Store only
non-secret settings in that file.

Set the runtime environment variables below from the same provisioned credentials.

| Environment variable | Value |
| --- | --- |
| `COLDGUARD_MQTT_DEVICE_USERNAME` | `device-coldguard-001` |
| `COLDGUARD_MQTT_DEVICE_PASSWORD` | Device principal password |
| `COLDGUARD_MQTT_INGEST_USERNAME` | `backend-ingest` |
| `COLDGUARD_MQTT_INGEST_PASSWORD` | Ingestion principal password |
| `MQTT_COMMAND_PASSWORD` | Password provisioned for `backend-command` through `MOSQUITTO_COMMAND_PASSWORD` |
| `CG_OPERATOR_TOKEN`, `CG_ARM_OPERATOR_TOKEN`, `CG_CLEAR_OPERATOR_TOKEN` | Distinct bearer tokens for desired setpoint, ARM intent and fault clear. An unprovisioned route refuses writes. |

## Start, check and stop

Install and migrate from the repository root. Continue to startup after
migration succeeds.

```bash
set -euo pipefail
cd backend
uv sync --locked --extra gateway --extra inference
uv run --no-sync alembic -c alembic.ini upgrade head
```

From `backend/`, run these commands at the corresponding stage.

| Stage | Command |
| --- | --- |
| Initialize full runtime state and check credentials | `uv run --no-sync python -m integration.launch_runtime setup` |
| Start with the gateway | `uv run --no-sync python -m integration.launch_runtime start` |
| Start software only | `uv run --no-sync python -m integration.launch_runtime start --no-gateway` |
| Check services and the gateway session | `uv run --no-sync python -m integration.launch_runtime status` |
| Stop | `uv run --no-sync python -m integration.launch_runtime stop` |

The default dashboard is at [127.0.0.1:8090](http://127.0.0.1:8090/).
The software-only start requires the database and ingest credentials. It skips
serial access and electrical OFF verification, leaves the watcher in
monitor-only mode, and can skip the full `setup` credential check. A gateway
start completes after the gateway publishes a fresh authenticated session.
The launcher checks the child processes throughout startup and tears down
partial startup on failure. The runtime stores state and logs under the checkout's
`runtime/controller/` directory. Stop the runtime before stopping PostgreSQL
and Mosquitto.

The gateway binds USB VID/PID and serial number or location before and after
opening a handle. A COM port is only a locator. With the gateway present,
shutdown stops the controller before requesting canonical Safe OFF, then stops
the remaining services. Applied STOP and electrical OFF require fresh evidence
from the same authenticated gateway session after the request. Electrical OFF
also requires valid current below 0.1 A.

## Firmware profiles and safety

`SAFE_SHADOW` with TEC200 selected is the runtime default. A profile selection
alone grants no actuator authority. The [default firmware configuration](../firmware/main/coldguard_config.h)
disables the output stage and sets requested duty to zero. The owner-reported
hardware has no dedicated cold-side probe or physical interlock. The distinct
attended commissioning build records those omissions as supervised exceptions.
An instrumented physical trial and separate electrical and thermal acceptance
are still required for release claims about the consolidated images.

| Commissioning profile | Duty | Timing | Current stop | T2 hot-side stop | Supply window |
| --- | --- | --- | --- | --- | --- |
| TEC200 | 200 permille | 30-second timed run | 5.0 A | 40.0 °C | 10.0–13.2 V |
| TEC1000 | 1000 permille | Explicit continuous request with supervised STOP, firmware fault and AI lease bounds | 10.0 A | 40.0 °C | 10.0–13.2 V |

The [build tool](../firmware/tools/commissioning_build.py) and
[gateway profile definitions](../backend/integration/supervised_profile.py)
own the limits. The host requires current strictly below the ceiling before
starting. The firmware overcurrent trip checks measured current above the
ceiling. The TEC1000 30-second timed-command limit is reported as metadata
during continuous AI operation. These are attended demo envelopes. A certified
continuous rating, production approval and physical qualification remain open.

## Supervised active AI

Obtain evidence-owner approval for [Temp60 and the TEC1000 envelope](product-verification.md)
before enabling `SUPERVISED_ACTIVE`. The matching commissioning firmware must
report the TEC1000 profile, six resolved limits, `continuous_allowed=1` and
the AI demo lease. See [firmware lineage](product-verification.md#firmware-lineage-and-physical-evidence)
for build identity.

From `backend/`, select the mode explicitly. Startup can proceed before a
grant exists, with AI commands refused.

```bash
uv run --no-sync python -m integration.launch_runtime start --mode SUPERVISED_ACTIVE
```

After `status` shows a fresh authenticated session, the supervisor provisions
`runtime/controller/supervisor-grant.json` at the repository root. The
[grant validator](../backend/integration/supervised_ai_controller.py) requires
schema `coldguard.leader.supervisor_grant.v1`, source
`OPERATOR_SUPERVISOR_GRANT`, the session's `device_id` and `boot_id`, profile
`TEC1000`, a 32-character lowercase hexadecimal `grant_id`, a timezone-aware
future `expires_at` and `physical_authority` set to `GATEWAY`.

The session watcher starts the controller for the current gateway session.
If the controller exits, the watcher logs `CONTROLLER_EXITED` with the exit code
and holds supervised operation through reconnects in that device boot. Check the
runtime logs and disarm before restarting supervised operation. Prepare a fresh
operator ARM and, after a new device boot, a grant for that boot.
The controller independently requires the supervisor grant and strict ARM
intent (`source=OPERATOR_INTENT`, `physical_authority=NONE`, `armed=true`).
Use a loopback API client with JSON and the route-specific
`Authorization: Bearer` token. The bundled HTML controls are read-only.

| POST route | Body |
| --- | --- |
| `/api/leader/setpoint` | `setpoint_c`, a number |
| `/api/leader/ai/arm` | `armed`, a Boolean |
| `/api/leader/ai/clear` | `expected_boot`, the fresh boot ID |

Desired setpoint and ARM writes record operator intent. The gateway is the
sole serial authority. Forecast, PUBACK, command ACK and applied telemetry
provide decision or feedback evidence. The first eligible positive command
becomes `ARM` plus `AISTART`. Later eligible decisions renew `AILEASE` for
3000 ms. With command silence, firmware expires the lease to OFF.

## CLEAR, recovery and Safe OFF

CLEAR requires the independent `CG_CLEAR_OPERATOR_TOKEN` and the fresh
expected boot. The gateway processes the mailbox only when grant, START, STOP
and AI authority are idle. It sends the current-boot AUTH token once. Confirmed
CLEAR rejects the old AI run and requires a later explicit ARM.

AUTH recovery reset is disabled by default. `--auth-recovery` allows one reset
per reconnect epoch only after affirmative AUTH absence, fresh same-session
telemetry, applied OFF/0 and disarm, no fault and an idle CLEAR owner. Software
tests use an injected reset executor.

Safe OFF records STOP request, device acceptance, applied OFF/0 and fresh
electrical OFF separately. Contradictory applied ON or nonzero duty defeats
electrical verification. If shutdown reports electrical OFF unverified, treat
the device as live until fresh current confirms OFF.

## Individual services and manual commissioning

Use individual entry points from `backend/` for diagnosis. The full runtime
owns its gateway, watcher and controller. Keep a single serial owner and a
single controller for each session.

| Component | Entrypoint |
| --- | --- |
| Backend | `uv run --no-sync python -m integration.launch_backend` |
| Gateway | `uv run --no-sync python -m integration.launch_gateway` |
| Dashboard | `uv run --no-sync python -m integration.launch_dashboard` |
| Controller | `uv run --no-sync python -m integration.launch_controller` |
| Watcher | `uv run --no-sync python -m integration.launch_session_watcher` |
| Safe OFF | `uv run --no-sync python -m integration.launch_safe_off` |

The [attended TEC200 console](../backend/scripts/tec200_operator_console.py)
uses the gateway's `--operator-console`, a typed `GRANT TEC200`, fresh BOOT/AUTH,
correlated ACK, firmware ARM/START and measured final OFF/0. Historical H8
traces and earlier signed-off trials apply to their original builds and fixtures.

Historical demonstration and current software evidence are listed in [product verification](product-verification.md).

For backend-specific operation and recovery, see the [backend handover index](../backend/HANDOVER.md).
