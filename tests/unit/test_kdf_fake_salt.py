from distributed_storage.auth.kdf import fake_salt, meets_floors
from distributed_storage.core.config import Settings

KEY = b"k" * 32


def test_fake_salts_are_deterministic_sixteen_bytes() -> None:
    salt = fake_salt(KEY, "ghost@example.com")
    assert len(salt) == 16
    assert salt == fake_salt(KEY, "ghost@example.com")


def test_fake_salts_differ_per_email_and_per_key() -> None:
    assert fake_salt(KEY, "a@example.com") != fake_salt(KEY, "b@example.com")
    assert fake_salt(KEY, "a@example.com") != fake_salt(b"j" * 32, "a@example.com")


def test_floors_are_enforced_on_each_parameter(settings: Settings) -> None:
    ok = (
        settings.kdf_min_time_cost,
        settings.kdf_min_memory_kib,
        settings.kdf_min_parallelism,
    )
    assert meets_floors(*ok, settings) is True
    assert meets_floors(ok[0] - 1, ok[1], ok[2], settings) is False
    assert meets_floors(ok[0], ok[1] - 1, ok[2], settings) is False
    assert meets_floors(ok[0], ok[1], ok[2] - 1, settings) is False
