import hashlib
import json
import math
import shutil
import sys
from pathlib import Path

import pytest

WORKTREE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKTREE / "backend"))
sys.path.insert(0, str(WORKTREE / "backend" / "src"))

from coldguard_backend.inference import InferenceUnavailable  # noqa: E402
from integration.live_inference import (  # noqa: E402
    load_demo_model, load_demo_regressor, model_contract, model_metadata,
)

TEMP60 = WORKTREE / "ml/models/temperature-forecast-60s-demo"
W15 = WORKTREE / "ml/models/synthetic-risk-research"
EXPECTED = {
    "model.ubj": "229374b60aab4c82d7cea075b33d0a24cf69c55c362d98ceffbf23de547b8232",
    "feature-schema.json": "3640b958e13678dfb09cf33758db9c6bccc8bee6b3a670cff6d2ca5b87a6760e",
    "model-manifest.json": "870b5a7ecf2ae1dd9da5ae15565e70487414695a0f9b14708054a75bcc2ff9fd",
}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_temp60_artifact_hashes_and_w15_identity_are_preserved():
    for name, expected in EXPECTED.items():
        assert _sha(TEMP60 / name) == expected
    assert _sha(W15 / "model.ubj") == (
        "25a8ef7a71817d4d45a2d9bc3b4d6889c2dbf576c4da514d59fab1f6fc263f7f")


def test_temp60_manifest_contract_is_distinct_from_w15():
    contract = model_contract(TEMP60)
    assert contract.model_version == "leader-real-temp60-xgb-demo-20261113"
    assert contract.model_task == "temperature_forecast"
    assert contract.objective == "reg:squarederror"
    assert contract.target_transform == "delta_from_current_chamber_mean"
    assert contract.baseline_feature_id == "T_chamber_mean_c"
    assert contract.feature_version == "CG-FEAT-1.1-REALSUBSET-BMEFREE"
    assert contract.horizon_s == 60
    assert contract.release_eligibility == "EXPERIMENTAL_DEMO_ONLY"
    assert len(contract.feature_names) == 16
    assert contract.feature_names[0] == "T_chamber_mean_c"
    assert "T_tec_hot_side_c" not in contract.feature_names
    assert model_metadata(TEMP60)["unit"] == "degC"

    w15 = model_contract(W15)
    assert w15.model_task == "risk_score"
    native = json.loads((W15 / "model.json").read_text(encoding="utf-8"))
    assert native["learner"]["objective"]["name"] == "binary:logistic"
    assert w15.release_eligibility == "NON_DEPLOYABLE_CANDIDATE"
    assert len(w15.feature_names) == 28
    assert w15.feature_names != contract.feature_names


def test_temp60_schema_hash_matches_canonical_and_file_domains():
    schema = json.loads((TEMP60 / "feature-schema.json").read_text(encoding="utf-8"))
    canonical = hashlib.sha256(
        json.dumps(schema, sort_keys=True).encode("utf-8")).hexdigest()
    assert canonical == "4cd608d8c08b3876e5b56752a07996ee930ff1731fdd3df2c9c15587062a4ef0"
    assert _sha(TEMP60 / "feature-schema.json") == EXPECTED["feature-schema.json"]


def test_provenance_sidecar_does_not_claim_owner_approval_or_superiority():
    record = json.loads((TEMP60 / "provenance.json").read_text(encoding="utf-8"))
    assert record["usage_scope"] == "EXPERIMENTAL_DEMO_ONLY"
    assert record["evidence_owner_approval"] is False
    assert record["training_records"]["immutable_trainer_to_artifact_binding"] is False
    assert record["recorded_holdout"]["persistence_wins"] is True
    assert record["recorded_holdout"]["metrics_recomputed_during_consolidation"] is False
    assert record["artifacts"] == EXPECTED


def test_temp60_loads_and_predicts_finite_delta_with_real_xgboost():
    pytest.importorskip("xgboost")
    regressor = load_demo_regressor(TEMP60)
    delta = regressor.predict({fid: 0.5 for fid in regressor.contract.feature_names})
    assert math.isfinite(delta)
    assert regressor.booster.num_features() == 16


def test_recorded_runtime_acceptance_vector_replays():
    pytest.importorskip("xgboost")
    features = {
        "T_chamber_mean_c": 24.166666666666668,
        "T_chamber_max_c": 24.3125,
        "T_chamber_min_c": 23.9375,
        "T_chamber_spread_c": 0.375,
        "T_center_c": 24.25,
        "T_bottom_c": 23.9375,
        "T_near_door_c": 24.3125,
        "rolling_mean_temperature_60s": 24.15387973958333,
        "rolling_std_temperature_60s": 0.015263412697610359,
        "rolling_min_temperature_60s": 24.104166666666668,
        "rolling_max_temperature_60s": 24.1875,
        "past_only_slope_c_per_min_60s": 0.04117996630049998,
        "past_only_temperature_delta_60s": 0.04166666666666785,
        "past_only_spatial_spread_60s": 0.41167579895833334,
        "cooling_voltage_v": 11.95,
        "cooling_current_a": 0.0,
    }
    regressor = load_demo_regressor(TEMP60)
    delta = regressor.predict(features)
    assert delta == pytest.approx(0.14549091458320618, abs=1e-12)
    assert features["T_chamber_mean_c"] + delta == pytest.approx(24.312157581249874, abs=1e-12)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "0.5"])
def test_regressor_rejects_invalid_feature_values(value):
    pytest.importorskip("xgboost")
    regressor = load_demo_regressor(TEMP60)
    features = {fid: 0.5 for fid in regressor.contract.feature_names}
    features[next(iter(features))] = value
    with pytest.raises(InferenceUnavailable):
        regressor.predict(features)


def test_model_roles_cannot_cross_loaders():
    with pytest.raises(InferenceUnavailable):
        load_demo_model("leader-real-temp60-xgb-demo-20261113", TEMP60)
    with pytest.raises(InferenceUnavailable):
        load_demo_regressor(W15)


def test_tampered_temp60_artifact_is_refused(tmp_path):
    for name in EXPECTED:
        shutil.copy2(TEMP60 / name, tmp_path / name)
    artifact = tmp_path / "model.ubj"
    artifact.write_bytes(artifact.read_bytes()[:-1] + bytes([artifact.read_bytes()[-1] ^ 1]))
    with pytest.raises(InferenceUnavailable):
        load_demo_regressor(tmp_path)
