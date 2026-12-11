import os
import stat
from pathlib import Path

import pytest

from distributed_storage.sdk.profile import (
    Profile,
    delete_profile,
    load_profile,
    safe_filename,
    save_profile,
)


def _profile() -> Profile:
    return Profile(
        base_url="http://localhost:8000",
        email="a@example.com",
        device_name="laptop",
        ed25519_private="AAAA",
        x25519_private="BBBB",
        token="token-value",
    )


def test_missing_profiles_load_as_none(tmp_path: Path) -> None:
    assert load_profile(tmp_path / "nope.json") is None


def test_profiles_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config" / "profile.json"
    save_profile(path, _profile())
    assert load_profile(path) == _profile()
    delete_profile(path)
    assert not path.exists()
    delete_profile(path)  # idempotent


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_profile_files_are_private_even_when_overwriting_a_loose_file(tmp_path: Path) -> None:
    path = tmp_path / "profile.json"
    path.write_text("{}")
    path.chmod(0o644)
    save_profile(path, _profile())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\system32\\config", "config"),
        ("/absolute/path/file.txt", "file.txt"),
        ("  spaced.txt  ", "spaced.txt"),
        ("", None),
        (".", None),
        ("..", None),
        ("dir/", None),
        ("nul\x00byte", None),
    ],
)
def test_untrusted_names_are_reduced_to_a_plain_file_name(name: str, expected: str | None) -> None:
    assert safe_filename(name) == expected
