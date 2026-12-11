import base64
import hashlib
import logging
from typing import Any

import pytest

from distributed_storage.sdk.crypto import KdfParams, generate_device_keys
from tests.integration.api.conftest import ApiFactory
from tests.integration.api.helpers import PASSWORD, Api, b64, dummy_sealed

WRONG = "a-completely-different-password-value"


async def test_register_then_duplicate_is_rejected(api: Api) -> None:
    first = await api.register()
    assert first.status_code == 201
    assert "user_id" in first.json()
    second = await api.register()
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "email_taken"


async def test_registration_can_be_disabled(api_factory: ApiFactory) -> None:
    async with api_factory(allow_registration=False) as api:
        response = await api.register()
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "registration_disabled"


async def test_registration_stores_key_material_but_never_the_secret(api: Api) -> None:
    payload = api.register_payload()
    response = await api.client.post("/v1/auth/register", json=payload)
    assert response.status_code == 201
    row = (
        await api.sql(
            "SELECT auth_scheme, kdf_salt, kdf_time_cost, kdf_memory_kib, kdf_parallelism, "
            "wrapped_account_key, auth_verifier FROM users"
        )
    )[0]
    assert row[0] == "argon2id-hkdf-v1"
    assert bytes(row[1]) == base64.b64decode(payload["kdf"]["salt"])
    assert (row[2], row[3], row[4]) == (1, 8, 1)
    assert bytes(row[5]) == base64.b64decode(payload["wrapped_account_key"])
    assert row[6].startswith("$argon2id$")
    assert payload["auth_secret"] not in row[6]


async def test_kdf_parameters_below_the_floor_are_rejected(api_factory: ApiFactory) -> None:
    async with api_factory(kdf_min_time_cost=2) as api:
        response = await api.register(kdf=KdfParams(time_cost=1, memory_kib=8, parallelism=1))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "kdf_too_weak"


@pytest.mark.parametrize("secret", ["too-short", ""])
async def test_a_weak_auth_secret_is_rejected_without_echoing_it(api: Api, secret: str) -> None:
    payload: dict[str, Any] = api.register_payload()
    payload["auth_secret"] = secret
    response = await api.client.post("/v1/auth/register", json=payload)
    assert response.status_code == 422
    if secret:
        assert secret not in response.text


async def test_a_malformed_wrapped_account_key_is_rejected(api: Api) -> None:
    payload = api.register_payload()
    payload["wrapped_account_key"] = b64(dummy_sealed(60))
    assert (await api.client.post("/v1/auth/register", json=payload)).status_code == 422


async def test_login_returns_the_key_material_the_client_needs(api: Api) -> None:
    await api.register()
    response = await api.login()
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert len(base64.b64decode(body["wrapped_account_key"])) == 61
    assert body["kdf"]["time_cost"] == 1
    assert body["kdf"]["memory_kib"] == 8


async def test_login_returns_a_bearer_token_that_authenticates(api: Api) -> None:
    token = await api.user_token()
    response = await api.client.get("/v1/devices", headers=api.auth(token))
    assert response.status_code == 200


async def test_wrong_password_and_unknown_account_are_indistinguishable(api: Api) -> None:
    await api.register()
    wrong = await api.login(password=WRONG)
    unknown = await api.login(email="nobody@example.com")
    assert wrong.status_code == unknown.status_code == 401
    wrong_error, unknown_error = wrong.json()["error"], unknown.json()["error"]
    assert wrong_error["code"] == unknown_error["code"] == "invalid_credentials"
    assert wrong_error["message"] == unknown_error["message"]


async def test_legacy_phase1_accounts_cannot_log_in(api: Api) -> None:
    await api.sql(
        "INSERT INTO users (email, auth_scheme, auth_verifier) "
        "VALUES ('legacy@example.com', 'argon2id-secret-v1', 'not-a-real-verifier')"
    )
    response = await api.login(email="legacy@example.com")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_credentials"
    reasons = [event[4].get("reason") for event in await api.audit("auth.login")]
    assert "legacy_account" in reasons


async def test_account_locks_after_repeated_failures_even_for_the_right_password(
    api: Api,
) -> None:
    await api.register()
    for _ in range(3):
        assert (await api.login(password=WRONG)).status_code == 401
    locked = await api.login()  # correct password, but the account is locked
    assert locked.status_code == 401
    assert locked.json()["error"]["code"] == "invalid_credentials"
    rows = await api.sql("SELECT failed_login_count, locked_until FROM users")
    assert rows[0][0] == 3
    assert rows[0][1] is not None


async def test_a_successful_login_resets_the_failure_counter(api: Api) -> None:
    await api.register()
    for _ in range(2):
        await api.login(password=WRONG)
    assert (await api.login()).status_code == 200
    rows = await api.sql("SELECT failed_login_count, locked_until FROM users")
    assert rows[0] == (0, None)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer not-a-real-token"},
        {"Authorization": "Basic YWxpY2U6cGFzcw=="},
        {"Authorization": "Bearer " + "x" * 500},
    ],
)
async def test_missing_or_invalid_credentials_get_a_uniform_401(
    api: Api, headers: dict[str, str]
) -> None:
    response = await api.client.get("/v1/devices", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"


async def test_logout_revokes_the_token(api: Api) -> None:
    token = await api.user_token()
    assert (await api.client.post("/v1/auth/logout", headers=api.auth(token))).status_code == 204
    assert (await api.client.get("/v1/devices", headers=api.auth(token))).status_code == 401


async def test_expired_sessions_are_rejected(api: Api) -> None:
    token = await api.user_token()
    await api.sql(
        "UPDATE sessions SET created_at = now() - interval '2 hours', "
        "expires_at = now() - interval '1 hour'"
    )
    assert (await api.client.get("/v1/devices", headers=api.auth(token))).status_code == 401


async def test_disabled_accounts_cannot_log_in_or_use_existing_tokens(api: Api) -> None:
    token = await api.user_token()
    await api.sql("UPDATE users SET status = 'disabled'")
    assert (await api.client.get("/v1/devices", headers=api.auth(token))).status_code == 401
    assert (await api.login()).status_code == 401


async def test_only_a_hash_of_the_token_is_stored(api: Api) -> None:
    token = await api.user_token()
    rows = await api.sql("SELECT token_hash FROM sessions")
    assert len(rows) == 1
    assert bytes(rows[0][0]) == hashlib.sha256(token.encode()).digest()


async def test_device_public_keys_are_registered_at_first_login(api: Api) -> None:
    await api.user_token(device="laptop")
    keys = api.keys_for("laptop")
    row = (await api.sql("SELECT ed25519_public_key, x25519_public_key FROM devices"))[0]
    assert bytes(row[0]) == keys.ed25519_public_bytes
    assert bytes(row[1]) == keys.x25519_public_bytes


async def test_a_device_name_cannot_be_reused_with_different_keys(api: Api) -> None:
    await api.user_token(device="laptop")
    api.device_keys["laptop"] = generate_device_keys()  # an impostor with the same device name
    response = await api.login(device="laptop")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "device_key_mismatch"


async def test_secrets_and_tokens_never_appear_in_logs(
    api: Api, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    token = await api.user_token()
    registered_secret = api.last_auth_secret
    await api.login(password="a-wrong-password-that-must-not-be-logged")
    wrong_secret = api.last_auth_secret
    await api.client.get("/v1/devices", headers=api.auth(token))
    everything = "\n".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    for sensitive in (
        PASSWORD,
        token,
        "a-wrong-password-that-must-not-be-logged",
        registered_secret,
        wrong_secret,
    ):
        assert sensitive
        assert sensitive not in everything
