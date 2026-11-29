# ColdGuard verification and research

## As-built hardware

The [owner's wiring record](hardware-wiring.docx) is retained byte-for-byte
(SHA-256 `7287bd731b847b9bc989ee88c2e61634dee5fb86442000dc893e2e65ce6d2205`).
The recorded wiring uses GPIO33 for 1-Wire, GPIO21/34 for the chamber BME280
at I²C address `0x76`, GPIO35 for the MC-38, GPIO36/37 for the 9600 8N1
TTL485/PZEM-017 link and GPIO5/6/10 for IBT-2 PWM and paired enables. These
assignments agree with the [firmware pin definitions](../firmware/main/coldguard_config.h).
The wiring record covers the 3.3 V and 5 V distribution, UART RX divider,
50 A/75 mV shunt, fuse layout and independently powered fans. Ampacity,
calibration and physical acceptance require separate evidence.

| Probe and ROM | Recorded role | Current use |
| --- | --- | --- |
| T1 `287088CA00000051` | Chamber center | Firmware `t_inside_c` and Temp60 chamber input |
| T2 `28AEBF2200000006` | TEC hot side | Firmware `t_hot_side_c` and supervised thermal protection |
| T3 `28CBE9CA00000072` | Chamber bottom | Firmware `raw_t3_c` and Temp60 chamber input |
| SPARE `283BE5C9000000A9` | Chamber near door | Firmware `raw_spare_c`, mapped to T4 by the forecast path |

Firmware labels the fourth channel SPARE and excludes it from its core
thermal-quality rollup. The [host forecast mapping](../backend/integration/live_inference.py)
uses that ROM as the third chamber-air input. T2 stays outside the chamber
aggregate. The BME280 measures air inside the box and is outside the Temp60
feature set. The as-built hardware has no dedicated cold-side probe or
physical interlock. See [firmware profiles and safety](runtime-operation.md#firmware-profiles-and-safety)
for the default behavior and the scope of the attended commissioning exception.

The owner wiring record and the current firmware and host mappings govern
live interpretation. The [original measurement design](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/01-physical-measurement-correctness-contract.md)
and the [historical commissioning write-up](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/06-tec-commissioning-safety-and-limits.md)
contain earlier channel assumptions.

## Model contracts and limits

- [Temp60 manifest](../ml/models/temperature-forecast-60s-demo/model-manifest.json),
  [feature schema](../ml/models/temperature-forecast-60s-demo/feature-schema.json)
  and [provenance](../ml/models/temperature-forecast-60s-demo/provenance.json).
  Temp60 estimates the +60-second delta for chamber temperature. Its
  classification is `EXPERIMENTAL_DEMO_ONLY`. Persistence scored better on
  the recorded chronological holdout. The provenance record documents a
  missing immutable trainer-to-artifact binding and a chamber-aggregation
  discrepancy between the dataset manifest and trainer. Evidence-owner
  approval is open. Field accuracy, comparative control benefit and production
  eligibility require separate evidence.
- [W15 synthetic risk artifact and manifest](../ml/models/synthetic-risk-research/) and
  [historical experiment report](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/ml/reports/W15/A3-report.md).
  W15 uses a separate schema and objective from Temp60. It produces a risk
  score for synthetic software experiments and has no real calibration
  population or frozen operating threshold.

Physical acceptance requires an instrumented trial on the identified firmware
and hardware configuration. Compare requested state, device ACK, applied duty,
valid current and thermal response for the same run and boot. Scientific
evaluation requires a locked data split, a persistence baseline and comparable
independent runs for reactive and predictive control. Record aborted and
invalid runs and preserve their predefined exclusion criteria. The [original
verification and experiment contract](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/03-verification-experiments-demo-coldguard.md)
records the campaign design.

## Replay the frozen research package

Run the verifier and original integrity tests with the locked ML environment.
The checkout must contain the Git objects for the [pinned source
revision](https://github.com/minhqng/predictive-cold-chain-aiot/tree/15026bb72f870a9fe0d5e5e9086cffdaf86d8786).
Set `REPLAY_OUTPUT` to an unused absolute directory outside the checkout.

```bash
cd ml
uv run --locked --extra test python scripts/replay_research_evidence.py --test --out "$REPLAY_OUTPUT"
```

For a shallow checkout or a source-only distribution, pass
`--source-root "$HISTORICAL_SOURCE"`. This must be the root of a separately
extracted source tree at the pinned revision, with the original repository
relative paths and bytes. For example, export it with
`git archive --format=zip --output=<absolute-zip-path> 15026bb72f870a9fe0d5e5e9086cffdaf86d8786`
from a checkout containing the commit, and extract the ZIP outside the product
checkout. The verifier, manifest, and original replay tests are pinned by
SHA-256. Ordinary product operation uses the checked-in models and configuration.

The replay uses the package's original contract bytes. Three
[contract snapshots](../evidence/research-contracts/) come from source
`181089b9b7bc679a4798a7b34524e6eceb83678a`; their SHA-256 values are
pinned by the frozen manifest. The verifier reports declared unavailable inputs
separately. Use the original source export to execute full historical ML
delivery and analysis tests under its locked environment. For the W23
integrity and reproducibility tests, use the replay command above so the
three earlier contract versions are materialized before pytest runs.

## Firmware lineage and physical evidence

The firmware source retains the product and supervised commissioning paths.
Existing isolated image SHA-256 values identify the software build outputs.

| Profile | Application SHA-256 |
| --- | --- |
| Product | `264a791fc06f06a49b8a70d08fc6445ec68a096ee81df247b49ecc8e3a7cd32e` |
| TEC200 | `526948097c5008c1980071ef4b3a2a4363b0043ed38c047e3fa246db9245a1d1` |
| TEC1000 | `e27ec648cd67dfc9edacf9b749dc4ad4ea9e7210de712117f9ee63ace64fd32f` |

The [historical hardware baseline](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/leader-integration/hardware-baseline.md)
records a 7.91 A supervised bench observation on the earlier image with
SHA-256 `def89390f102fe248eb177d9a8349b9e297e7413cc928d3896892f0aeebf5623`.
The submitted prototype
was demonstrated on hardware. The listed consolidated image hashes identify
software build outputs. Physical revalidation of these images remains open
because the submitted hardware is unavailable.

## Software verification

The [backend tests](../backend/tests/) cover Safe OFF, command and ACK
lifecycle, boot reconciliation, gateway leases and authenticated operations.
The native offline route preflight enforces the explicit owned loopback
database binding, including API and worker configuration correspondence,
before any network access; `test_operations.py` executes the documented
runbook block directly. The model contract tests load the retained artifact
and replay a recorded feature vector. Provider-dependent tests require
disposable PostgreSQL and authenticated Mosquitto. The integrated test uses
a fake serial transport, so its simulated applied-state feedback establishes
software behavior.

Run the affected backend tests from `backend/`. For the provider checks,
start disposable loopback PostgreSQL and Mosquitto using the
[provisioning instructions](runtime-operation.md#configure-postgresql-and-mqtt).
Set `COLDGUARD_TEST_DATABASE_URL` to the disposable database's SQLAlchemy URL.
Set `COLDGUARD_TEST_MQTT_HOST` and `COLDGUARD_TEST_MQTT_PORT` to the test broker,
and set `COLDGUARD_TEST_MQTT_DEVICE_PASSWORD`,
`COLDGUARD_TEST_MQTT_BACKEND_PASSWORD` and `COLDGUARD_TEST_MQTT_COMMAND_PASSWORD`
to the three corresponding test principal passwords. With those providers
absent, the provider tests report skips.

```bash
uv run --locked --extra test --extra gateway --extra inference python -m pytest -q -rs \
  tests/test_runtime_launchers.py tests/test_runtime_config.py tests/test_boot_reconciliation.py \
  tests/test_safe_off.py tests/test_runtime_functional_closure.py \
  tests/test_broker_security.py tests/test_model_artifact_contract.py
```

Run the historical ML CLI regression from `ml/` in the pinned source export
so the subprocesses receive the required report inputs, locked XGBoost
installation and ML modules. Report external-data skips separately.

```bash
uv run --locked --extra test python -m pytest -q -rs \
  tests/test_benchmark_g3_w12.py tests/test_horizon_engineering.py tests/test_xgb_benchmark.py \
  -k 'cli or manifest_records_w06_input'
```

The earlier combined component run recorded 2,741 passed, 12 failed and
4 skipped. The ML CLI command and the frozen replay exercise the affected
cases in their respective environments while preserving that original result.

The supported integrated runtime is the checkout, with its firmware profiles,
host launchers and model artifacts. The backend wheel contains the service
package under `backend/src` and supports backend-only deployment.

## Source provenance

The integrated source revision preserves contributor history. The
[original architecture](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/00-project-scope-architecture.md)
and [closed-loop contracts](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/02-aiot-closed-loop-engineering.md)
record the design intent. The [release source ledger](https://github.com/minhqng/predictive-cold-chain-aiot/blob/15026bb72f870a9fe0d5e5e9086cffdaf86d8786/docs/leader-integration/provenance.md)
records earlier source reconciliation and contributor provenance.

Obtain owner approval for Temp60 and for the supervised active mode and
TEC1000 operating envelope before enabling supervised active operation.

## Evidence policy and historical access

The product tree carries only what the product and its tests need: runtime
assets, functional fixtures, the frozen model namespaces with their exact
training sources, the research contract snapshots and this verification
record. Development dossiers, weekly/member evidence, campaign records,
pre-integration reports and raw execution logs were archived out of the
repository.

Every removed historical artifact is recoverable in two ways:

* the immutable revision `15026bb72f870a9fe0d5e5e9086cffdaf86d8786` in this
  repository's history (`git show 15026bb:<path>`); and
* the byte-verified external archive recorded in the delivery evidence.

Historical verification runs against the pinned sources through two replay
mechanisms: `ml/scripts/replay_research_evidence.py` (frozen research
package) and `firmware/tools/replay_dossier_validation.py` (archived
hardware dossiers). Normal product installation and runtime never reads the
archive.

The fifteen Temp60 training sources are retained byte-identical under
[training-sources](../ml/models/temperature-forecast-60s-demo/training-sources/)
with their original frozen dataset names: those names are the identities
recorded in the model manifest's `source_hashes`, so renaming them would
break the frozen provenance binding.
