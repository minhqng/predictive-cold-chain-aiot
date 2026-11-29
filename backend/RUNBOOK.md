# Local digital-stack runbook

For an explicitly **owned local demo/rehearsal**, not a production deployment or
hardware session. Instructions are not execution evidence. Record the selected
checkout, provider ownership, dependency/image versions, commands and results in
a separate restricted rehearsal report. A native run does not prove Compose;
an agent's self-run does not prove another member's handover acceptance.

## Preflight and secrets

- Select a fresh clone and unique owned Compose project/provider namespace.
  Check that the intended loopback ports are free; never adopt or stop an
  unrelated PostgreSQL, broker, backend or Docker project.
- Provision the Python minor version and locked dependency cache in advance.
  For Compose, provision the pinned images and built backend image **before** the
  offline rehearsal. A missing image/cache is a blocker, not permission to fall
  back to a public provider or silently download during the demo.
- Retrieve local credentials from the operator's approved restricted storage.
  Configuration keys live in [`infra/.env.example`](../infra/.env.example) and
  [`ColdGuardConfig`](src/coldguard_backend/config.py). Keep real values in the
  untracked per-checkout environment/password files, never in reports or Git.
  Development placeholders are only for isolated disposable loopback fixtures.
- [`provision-dev.sh`](../infra/mosquitto/provision-dev.sh) provisions
  `device-coldguard-001`, `backend-ingest` and `backend-command` using the pinned
  image. Supply three distinct passwords through the exported
  `MOSQUITTO_DEVICE_PASSWORD`, `MOSQUITTO_BACKEND_PASSWORD` and
  `MOSQUITTO_COMMAND_PASSWORD` variables. Run it from the repository root with
  `bash infra/mosquitto/provision-dev.sh` in a fresh owned checkout. It replaces
  `infra/mosquitto/passwd` and its temporary file. Existing credentials require
  explicit approval to rotate. Keep command credentials out of the rehearsal
  backend environment. The Compose backend uses only the ingest identity.
- Keep public API access on trusted loopback. Run-registration/transition APIs
  are local operator surfaces, not authenticated public Internet APIs. Do not
  enable a command publisher, official authority or hardware during this drill.

## Start: Compose route

Requires a working Docker Compose v2 runtime and pre-staged images. The pinned
topology is [`infra/compose.yaml`](../infra/compose.yaml); commands below are the
documented route, **not a claim they ran on this machine**. `$PROJECT` is the
new owned project name; `infra/.env` is the private per-checkout configuration.
Run this as one Bash script/block with fail-fast enabled, not as independent
commands that continue after an error. Inspect the installed Compose help for
`up --wait/--wait-timeout`; a version without them is a setup blocker.

```sh
set -euo pipefail
docker compose --project-name "$PROJECT" -f infra/compose.yaml --env-file infra/.env config --quiet
# Images must already exist. Do not pull/build during an offline demo.
docker compose --project-name "$PROJECT" -f infra/compose.yaml --env-file infra/.env up -d --wait --wait-timeout 60 --pull never --no-build postgres mosquitto
# Install schema before starting acquisition/backend subscribers.
docker compose --project-name "$PROJECT" -f infra/compose.yaml --env-file infra/.env run --rm --no-deps backend .venv/bin/alembic -c alembic.ini upgrade head
docker compose --project-name "$PROJECT" -f infra/compose.yaml --env-file infra/.env up -d --pull never --no-build backend
docker compose --project-name "$PROJECT" -f infra/compose.yaml --env-file infra/.env ps
```

The bounded wait uses the PostgreSQL **TCP** readiness healthcheck. Any wait
or authenticated Alembic failure stops the block before backend/subscriber startup.
Check broker credentials and subscription readiness after migration with the
health and logs procedure below. For an ACK/recovery rehearsal, set
`COLDGUARD_MQTT_INGEST=true`, `COLDGUARD_MQTT_ACK_INGEST=true` and
`COLDGUARD_RECONCILE_COMMANDS=true` in the private Compose environment before
starting the backend.

The image includes `alembic.ini`, migration source and operator scripts. Frozen
export/build commands still run from the clean **host Git checkout**: the runtime
image intentionally does not contain `.git`, test fixtures or PostgreSQL client
binaries. Do not invent clean Git provenance inside that image.

If Docker/Compose/images are absent, mark clean Compose deployment **NOT RUN** and
use the separately owned native route below for the independent software work.
Do not install or reconfigure system services without authorization.

## Start: provisioned native/offline route

Use operator-provisioned PostgreSQL/TimescaleDB and authenticated Mosquitto on
explicit owned loopback ports. Set `DATABASE_URL` in the private environment
to a direct `127.0.0.1` SQLAlchemy URL with driver `postgresql+psycopg`, the
explicit port, database and provisioned credentials. This URL takes precedence
over the individual `POSTGRES_*` settings for HTTP, migrations, MQTT ingest and
ACK ingest. Set `MQTT_HOST`, `MQTT_PORT`, `MQTT_USERNAME` and `MQTT_PASSWORD`
for the owned broker and the `backend-ingest` identity.

Verify provider ownership first. The configuration check below validates the
explicit connection target without connecting. Run the native commands from
`backend/` as one fail-fast Bash block.

```sh
set -euo pipefail
mkdir -p ../evidence-out
uv sync --offline --locked --extra test
uv run --offline --locked python - <<'PY'
import os
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

explicit = os.environ.get("DATABASE_URL", "").strip()
if not explicit:
    raise SystemExit("Set the explicit owned DATABASE_URL before network access")
worker_names = ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB",
                "POSTGRES_USER", "POSTGRES_PASSWORD")
worker_env = {name: os.environ.get(name, "").strip() for name in worker_names}
missing = [name for name in worker_names if not worker_env[name]]
if missing:
    raise SystemExit("Bind the worker database environment before network access: "
                     + ",".join(missing))
try:
    target = make_url(explicit)
except (ArgumentError, TypeError, ValueError):
    raise SystemExit("Invalid database configuration") from None
if (target.drivername != "postgresql+psycopg" or target.host != "127.0.0.1"
        or not target.port or not target.database or target.query):
    raise SystemExit("Select the explicit owned direct-loopback database before network access")
if (worker_env["POSTGRES_HOST"] != target.host
        or worker_env["POSTGRES_PORT"] != str(target.port)
        or worker_env["POSTGRES_DB"] != target.database
        or worker_env["POSTGRES_USER"] != (target.username or "")):
    raise SystemExit("API and worker configuration target different databases before network access")
print("Database configuration correspondence checked (credentials not displayed)")
PY
uv run --offline --locked alembic -c alembic.ini upgrade head
uv run --offline --locked alembic -c alembic.ini current
uv run --offline --locked python scripts/check_stack.py --database-only --output ../evidence-out/schema-readiness.json
uv run --offline --locked uvicorn coldguard_backend.main:app --host 127.0.0.1 --port 8000
```

Start only the subscribers intended by the profile. For the ACK/recovery scenes,
set `COLDGUARD_MQTT_INGEST=true`, `COLDGUARD_MQTT_ACK_INGEST=true` and
`COLDGUARD_RECONCILE_COMMANDS=true` **after migrations**, before starting the
backend. Startup reconciliation records uncertainty/expiry; it is not a replay
publisher. Optional gateway/inference extras need their pre-provisioned locked
cache; an official model/authority is not required for the software-only drill.

## Health and logs

`GET /health` and the Compose backend healthcheck report liveness. After
migration, use the `backend/` directory of the host checkout, its locked
dependencies and the owned direct-loopback database binding for the full
readiness check.

```sh
uv run --offline --locked python scripts/check_stack.py --backend http://127.0.0.1:8000 --require-mqtt --require-ack --output ../evidence-out/runtime-readiness.json
```

[`check_stack.py`](scripts/check_stack.py) owns the checked schema inventory and
required readiness fields. It returns nonzero for NOT_READY, rejects ambiguous
origins, ignores proxies and refuses redirects. Existing reports are not
overwritten. Read-only schema/table checks are not a physical or security
certification. Use unique report names outside immutable packages.
Pre-create the owned report directory. Parent-relative operator output roots are
supported; internal artifact dot-navigation/device/alias names are still refused.
Use the same owned database for the host readiness probe and the backend.
With a Compose backend, the host URL uses the published loopback address and
the container uses the service name. Confirm that both reach the selected
project database. Startup reconciliation has a separate result and must be
enabled for the recovery scene.

```sh
docker compose --project-name "$PROJECT" -f infra/compose.yaml --env-file infra/.env logs --no-color --tail 100 backend mosquitto postgres
```

For native processes retain the stdout/stderr files from their owned launch
console. Separate startup/build logs from broker/backend incident artifacts.
Runtime metrics and structured log fields are documented in
[platform recovery](PLATFORM_RECOVERY.md#runtime-observability). Counters reset on
restart; reconcile durable DB histories rather than adding overlapping counters.
Keep credentials out of shareable logs; denied broker traffic may have no raw row.

## Broker auth/TLS and reconnect troubleshooting

The principal/topic authority is [`acl.conf`](../infra/mosquitto/acl.conf), with
anonymous access disabled by [`mosquitto.conf`](../infra/mosquitto/mosquitto.conf).
The device identity publishes data and reads commands for `coldguard-001`.
The ingest identity only reads device data. The command identity only publishes
commands for `coldguard-001`. Keep anonymous access disabled and preserve the
topic ACLs when diagnosing authentication failures.

For an explicitly provisioned TLS rehearsal, use
[`mosquitto-tls.conf`](../infra/mosquitto/mosquitto-tls.conf) and the separate
[TLS/auth instructions](SECURITY_INFERENCE.md#tls-and-mqtt-identities). The server
certificate SAN must match `MQTT_HOST`; provision the CA and key privately,
configure the trusted CA bundle and TLS listener, and preserve hostname/trust
failures separately from MQTT auth/ACL denial. The default Compose file remains
the isolated non-TLS development profile; it does not silently enable TLS.

If readiness fails, check in order: owned PID/port → DB/schema → broker TCP/TLS →
credential refusal → SUBACK readiness → ingestion/reconciliation evidence.
Broker recovery clears/resets subscriptions; it does not prove a device mode or
physical SAFE_LOCAL. [Outage resynchronization](PLATFORM_RECOVERY.md#outage-resynchronization)
owns dispatch/expiry/boot/replay fences. Restart only the process/project you own.

## Backup and clean restore

Use matching PostgreSQL major/TimescaleDB versions and the host's approved
`pg_dump`/`pg_restore` paths. The exact archive/freeze route is in
[campaign operations](CAMPAIGNS.md#wave-block-archive-and-restore). Take the later
**post-freeze** backup to retain the immutable freeze record; keep the original
pre-freeze source archive and its distinct identity too.

Restore into a different empty owned DB with TimescaleDB pre-provisioned through
[`001_extensions.sql`](../infra/postgres/init/001_extensions.sql). **Do not migrate
the restore target first.** The restore verifier rejects existing application
tables, mismatched receipts/fingerprints and missing evidence. Retain the actual
restore report; an archive receipt alone says restore is not yet verified.
Rebuilding the [final JSON package](FINAL_DATA_PACKAGE.md) uses the unchanged
frozen/incident bytes, the same builder commit/time and the separately trusted
manifest anchors. Compare all retained table fingerprints and package bytes.

Never migrate an active frozen physical campaign as a routine demo repair.
Stop and follow the documented Doc03 emergency stop/restart/comparability rule.
Do not remove failed attempts or repair missing measurements to make a demo pass.

## Scenes and stop

Use a separately registered `SOFTWARE_SIMULATION` run and provisioned software
peer. `coldguard_backend.simulator` publishes only synthetic input; it is not a
hardware client. Show:

- live API/Twin **desired, reported and derived separately**; synthetic samples
  must not be promoted to authoritative reported physical state;
- `/api/runs/{run_id}/timeline` and the scoped event/telemetry pages;
- `/api/commands/{command_id}/timing` and the command trace: intent/PUBACK/ACK are
  distinct; an OFF intent-only rehearsal publishes no command;
- broker disconnect → NOT_READY → owned restart/resubscribe → renewed ingestion,
  without a fabricated boot, automatic uncertain-command replay or physical claim.

Use Ctrl+C in the owned native launch console for graceful stop. For the owned
Compose project use `stop` or `down` **without volume deletion**. Never kill all
matching processes or delete shared volumes/evidence. Snapshot completed
rehearsal artifacts before teardown.

For another-member handover, let that real member execute this route while C
observes. Record identity, commands, failures and any manual intervention.
An undocumented manual fix is a documentation defect to correct and rerun;
agent/self-run evidence cannot stand in for that independent human acceptance.
