from pathlib import Path

import pytest
from pydantic import ValidationError

from distributed_storage.core.config import Settings

LONG_PASSWORD = "a-long-enough-production-password-0123"
LONG_SALT_KEY = "a-long-enough-fake-salt-key-0123456789"


def test_defaults_are_safe(settings: Settings) -> None:
    assert settings.allow_registration is False
    assert settings.max_upload_bytes == 4 * 1024 * 1024
    assert settings.session_ttl_minutes == 720
    assert (settings.argon2_time_cost, settings.argon2_memory_cost_kib) == (3, 65536)
    assert settings.kdf_fake_salt_key is None


def test_there_is_no_plaintext_upload_switch_any_more(settings: Settings) -> None:
    assert not hasattr(settings, "allow_dev_plaintext_upload")


def test_production_requires_a_stable_fake_salt_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISTRIBUTED_STORAGE_ENV", "prod")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_DB_PASSWORD", LONG_PASSWORD)
    with pytest.raises(ValidationError):
        Settings.load(_env_file=None)
    monkeypatch.setenv("DISTRIBUTED_STORAGE_KDF_FAKE_SALT_KEY", "too-short")
    with pytest.raises(ValidationError):
        Settings.load(_env_file=None)
    monkeypatch.setenv("DISTRIBUTED_STORAGE_KDF_FAKE_SALT_KEY", LONG_SALT_KEY)
    assert Settings.load(_env_file=None).is_prod


def test_fake_salt_key_is_masked_and_can_come_from_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret_file = tmp_path / "salt_key"
    secret_file.write_text(LONG_SALT_KEY + "\n", encoding="utf-8")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_ENV", "dev")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_DB_PASSWORD", LONG_PASSWORD)
    monkeypatch.setenv("DISTRIBUTED_STORAGE_KDF_FAKE_SALT_KEY_FILE", str(secret_file))
    loaded = Settings.load(_env_file=None)
    assert loaded.kdf_fake_salt_key is not None
    assert loaded.kdf_fake_salt_key.get_secret_value() == LONG_SALT_KEY
    assert LONG_SALT_KEY not in repr(loaded)


def test_kdf_defaults_must_meet_the_floors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISTRIBUTED_STORAGE_ENV", "dev")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_DB_PASSWORD", LONG_PASSWORD)
    monkeypatch.setenv("DISTRIBUTED_STORAGE_KDF_MIN_TIME_COST", "9")
    with pytest.raises(ValidationError):
        Settings.load(_env_file=None)


def test_node_failure_thresholds_must_be_ordered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISTRIBUTED_STORAGE_ENV", "dev")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_DB_PASSWORD", LONG_PASSWORD)
    monkeypatch.setenv("DISTRIBUTED_STORAGE_NODE_FAILURES_TO_SUSPECT", "6")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_NODE_FAILURES_TO_DOWN", "5")
    with pytest.raises(ValidationError):
        Settings.load(_env_file=None)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_UPLOAD_BYTES", "0"),
        ("MAX_UPLOAD_BYTES", str(65 * 1024 * 1024)),
        ("SESSION_TTL_MINUTES", "0"),
        ("ARGON2_MEMORY_COST_KIB", "4"),
        ("LOGIN_MAX_FAILURES", "0"),
        ("KDF_MIN_MEMORY_KIB", "4"),
    ],
)
def test_out_of_range_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv("DISTRIBUTED_STORAGE_ENV", "dev")
    monkeypatch.setenv("DISTRIBUTED_STORAGE_DB_PASSWORD", LONG_PASSWORD)
    monkeypatch.setenv(f"DISTRIBUTED_STORAGE_{name}", value)
    with pytest.raises(ValidationError):
        Settings.load(_env_file=None)
