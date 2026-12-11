import base64
from typing import Any

import pytest
from pydantic import ValidationError

from distributed_storage.auth.schemas import (
    ChangePasswordRequest,
    LoginRequest,
    RegisterRequest,
)
from distributed_storage.files.schemas import CreateFileRequest
from distributed_storage.formats import MAX_METADATA_BYTES, WRAPPED_KEY_BYTES

SECRET = "a-sufficiently-long-secret"


def _b64(length: int, first: int = 1) -> str:
    return base64.b64encode(bytes([first]) + b"x" * (length - 1)).decode()


def _kdf(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "salt": _b64(16, 7),
        "time_cost": 3,
        "memory_kib": 65536,
        "parallelism": 4,
    }
    value.update(overrides)
    return value


def _register(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "email": "a@b.co",
        "auth_secret": SECRET,
        "kdf": _kdf(),
        "wrapped_account_key": _b64(WRAPPED_KEY_BYTES),
    }
    value.update(overrides)
    return value


def test_email_is_trimmed_and_lower_cased() -> None:
    request = RegisterRequest.model_validate(_register(email="  Alice@Example.COM "))
    assert request.email == "alice@example.com"


@pytest.mark.parametrize("email", ["no-at-sign", "a@b", "a b@c.de", "@x.io", "x@.io "])
def test_invalid_emails_are_rejected(email: str) -> None:
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(_register(email=email))


@pytest.mark.parametrize("secret", ["", "short", "x" * 15, "x" * 1025])
def test_auth_secret_length_is_bounded(secret: str) -> None:
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(_register(auth_secret=secret))


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(_register(role="admin"))


@pytest.mark.parametrize(
    "kdf",
    [
        _kdf(salt=_b64(15)),
        _kdf(salt=_b64(17)),
        _kdf(salt="!!not-base64"),
        _kdf(time_cost=0),
        _kdf(time_cost=65),
        _kdf(memory_kib=7),
        _kdf(memory_kib=4_194_305),
        _kdf(parallelism=0),
        _kdf(extra=1),
    ],
)
def test_invalid_kdf_parameters_are_rejected(kdf: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(_register(kdf=kdf))


@pytest.mark.parametrize(
    "wrapped",
    [_b64(WRAPPED_KEY_BYTES - 1), _b64(WRAPPED_KEY_BYTES + 1), _b64(WRAPPED_KEY_BYTES, first=2)],
)
def test_wrapped_keys_must_have_the_exact_size_and_format_byte(wrapped: str) -> None:
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(_register(wrapped_account_key=wrapped))


def _login(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "email": "a@b.co",
        "auth_secret": SECRET,
        "device_name": "  my laptop ",
        "ed25519_public_key": _b64(32),
        "x25519_public_key": _b64(32),
    }
    value.update(overrides)
    return value


def test_login_device_name_is_trimmed_and_checked() -> None:
    assert LoginRequest.model_validate(_login()).device_name == "my laptop"
    for bad in ["   ", "tab\there", "nul\x00byte", "x" * 65]:
        with pytest.raises(ValidationError):
            LoginRequest.model_validate(_login(device_name=bad))


@pytest.mark.parametrize("field", ["ed25519_public_key", "x25519_public_key"])
@pytest.mark.parametrize("length", [31, 33])
def test_device_public_keys_must_be_32_bytes(field: str, length: int) -> None:
    with pytest.raises(ValidationError):
        LoginRequest.model_validate(_login(**{field: _b64(length)}))


def test_change_password_requires_every_field() -> None:
    ok: dict[str, Any] = {
        "current_auth_secret": SECRET,
        "new_auth_secret": SECRET + "-new",
        "kdf": _kdf(),
        "wrapped_account_key": _b64(WRAPPED_KEY_BYTES),
    }
    ChangePasswordRequest.model_validate(ok)
    for missing in ok:
        partial = {k: v for k, v in ok.items() if k != missing}
        with pytest.raises(ValidationError):
            ChangePasswordRequest.model_validate(partial)


def _create(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "file_id": "3b2c1f0e-6a54-4f4a-9d2c-111111111111",
        "version_id": "3b2c1f0e-6a54-4f4a-9d2c-222222222222",
        "metadata_format": "enc-v1",
        "metadata_envelope": _b64(40),
        "wrapped_file_key": _b64(WRAPPED_KEY_BYTES),
        "size_bytes": 10,
    }
    value.update(overrides)
    return value


def test_create_file_request_decodes_the_opaque_fields() -> None:
    request = CreateFileRequest.model_validate(_create())
    assert len(request.metadata_envelope) == 40
    assert len(request.wrapped_file_key) == WRAPPED_KEY_BYTES


@pytest.mark.parametrize(
    "overrides",
    [
        {"metadata_format": "dev-plain-v0"},
        {"metadata_envelope": "!!!not-base64"},
        {"metadata_envelope": _b64(28)},  # shorter than a sealed value
        {"metadata_envelope": _b64(MAX_METADATA_BYTES + 1)},
        {"metadata_envelope": _b64(40, first=9)},
        {"wrapped_file_key": _b64(WRAPPED_KEY_BYTES - 1)},
        {"size_bytes": 0},
        {"file_id": "not-a-uuid"},
        {"metadata_envelope": 123},
    ],
)
def test_invalid_create_file_requests_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CreateFileRequest.model_validate(_create(**overrides))


def test_the_envelope_cap_is_inclusive() -> None:
    request = CreateFileRequest.model_validate(_create(metadata_envelope=_b64(MAX_METADATA_BYTES)))
    assert len(request.metadata_envelope) == MAX_METADATA_BYTES
