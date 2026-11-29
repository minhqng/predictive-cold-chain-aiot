"""Configuration profile behavior (C-W01-05).

Defects detected: an unknown profile silently accepted, an invalid port
accepted, credentials leaking through diagnostics, or precedence between
explicit argument / environment / default breaking.
"""

import pytest

from coldguard_backend.config import PROFILES, ColdGuardConfig


def test_default_profile_is_dev_without_environment():
    config = ColdGuardConfig.load(env={})
    assert config.profile == "dev"
    assert config.postgres_host == "localhost"
    assert config.mqtt_host == "localhost"


def test_each_canonical_profile_loads():
    for profile in PROFILES:
        assert ColdGuardConfig.load(env={"COLDGUARD_PROFILE": profile}).profile == profile


def test_unknown_profile_rejected():
    with pytest.raises(ValueError, match="unknown COLDGUARD_PROFILE"):
        ColdGuardConfig.load(env={"COLDGUARD_PROFILE": "prod"})


def test_explicit_profile_beats_environment():
    config = ColdGuardConfig.load(
        profile="integration", env={"COLDGUARD_PROFILE": "dev"}
    )
    assert config.profile == "integration"


def test_invalid_port_rejected():
    with pytest.raises(ValueError, match="POSTGRES_PORT"):
        ColdGuardConfig.load(env={"POSTGRES_PORT": "not-a-port"})
    with pytest.raises(ValueError, match="MQTT_PORT"):
        ColdGuardConfig.load(env={"MQTT_PORT": "99999"})


def test_database_url_uses_psycopg_dialect():
    config = ColdGuardConfig.load(env={"POSTGRES_PASSWORD": "fixture@:/#%"})
    from sqlalchemy.engine import make_url
    url = make_url(config.database_url)
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "fixture@:/#%"


def test_no_default_database_secret():
    with pytest.raises(ValueError, match="DATABASE_URL or POSTGRES_PASSWORD"):
        _ = ColdGuardConfig.load(env={}).database_url


def test_explicit_database_url_is_used_by_consumers_and_hidden():
    dsn = "postgresql+psycopg://fixture:explicit@127.0.0.1/disposable"
    config = ColdGuardConfig.load(env={"DATABASE_URL": dsn, "POSTGRES_PASSWORD": "fallback"})
    assert config.database_url == dsn
    assert "explicit@" not in repr(config)
    assert "fallback" not in repr(config)


def test_safe_summary_redacts_password():
    config = ColdGuardConfig.load(env={"POSTGRES_PASSWORD": "s3cret-value"})
    summary = config.safe_summary()
    assert "s3cret-value" not in str(summary)
    assert "redacted" in summary["postgres"]


def test_mqtt_credentials_default_to_empty_and_load_from_env():
    assert ColdGuardConfig.load(env={}).mqtt_username == ""
    config = ColdGuardConfig.load(
        env={"MQTT_USERNAME": "backend-ingest", "MQTT_PASSWORD": "mqtt-s3cret"}
    )
    assert config.mqtt_username == "backend-ingest"
    assert config.mqtt_password == "mqtt-s3cret"


def test_safe_summary_redacts_mqtt_password_but_names_principal():
    config = ColdGuardConfig.load(
        env={"MQTT_USERNAME": "backend-ingest", "MQTT_PASSWORD": "mqtt-s3cret"}
    )
    summary = config.safe_summary()
    assert "mqtt-s3cret" not in str(summary)
    assert "backend-ingest" in summary["mqtt"]
