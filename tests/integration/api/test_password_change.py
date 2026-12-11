import base64
from typing import Any

from distributed_storage.sdk.client import DistributedStorageClient
from distributed_storage.sdk.crypto import (
    KdfParams,
    derive_keys,
    generate_device_keys,
    new_key,
    new_salt,
    wrap_account_key,
)
from tests.integration.api.conftest import ApiFactory
from tests.integration.api.helpers import FAST_KDF, PASSWORD, Api, b64

NEW_PASSWORD = "a-brand-new-password-for-the-tests"


async def _change_request(
    api: Api, email: str, current_password: str, new_password: str, kdf: KdfParams = FAST_KDF
) -> dict[str, Any]:
    params = (await api.kdf_params(email)).json()
    current = derive_keys(
        current_password,
        base64.b64decode(params["salt"]),
        KdfParams(params["time_cost"], params["memory_kib"], params["parallelism"]),
    )
    salt = new_salt()
    new = derive_keys(new_password, salt, kdf)
    return {
        "current_auth_secret": current.auth_secret,
        "new_auth_secret": new.auth_secret,
        "kdf": {
            "salt": b64(salt),
            "time_cost": kdf.time_cost,
            "memory_kib": kdf.memory_kib,
            "parallelism": kdf.parallelism,
        },
        "wrapped_account_key": b64(wrap_account_key(new.kek_root, new_key())),
    }


async def test_changing_the_password_switches_the_credentials(api: Api) -> None:
    token = await api.user_token()
    payload = await _change_request(api, "alice@example.com", PASSWORD, NEW_PASSWORD)
    response = await api.client.post(
        "/v1/auth/change-password", headers=api.auth(token), json=payload
    )
    assert response.status_code == 204
    assert (await api.login(password=PASSWORD)).status_code == 401
    assert (await api.login(password=NEW_PASSWORD)).status_code == 200
    assert len(await api.audit("auth.password_changed")) == 1


async def test_other_sessions_are_revoked_but_the_current_one_continues(api: Api) -> None:
    laptop = await api.user_token(device="laptop")
    phone = await api.user_token(device="phone")
    payload = await _change_request(api, "alice@example.com", PASSWORD, NEW_PASSWORD)
    response = await api.client.post(
        "/v1/auth/change-password", headers=api.auth(laptop), json=payload
    )
    assert response.status_code == 204
    assert (await api.client.get("/v1/devices", headers=api.auth(laptop))).status_code == 200
    assert (await api.client.get("/v1/devices", headers=api.auth(phone))).status_code == 401


async def test_the_current_password_must_be_correct_and_failures_count_toward_lockout(
    api: Api,
) -> None:
    token = await api.user_token()
    payload = await _change_request(
        api, "alice@example.com", "not-the-current-password", NEW_PASSWORD
    )
    for _ in range(3):
        response = await api.client.post(
            "/v1/auth/change-password", headers=api.auth(token), json=payload
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_credentials"
    assert (await api.login()).status_code == 401  # locked after repeated failures
    failures = [e for e in await api.audit("auth.password_changed") if e[1] == "failure"]
    assert len(failures) == 3
    assert failures[0][4]["reason"] == "wrong_current_secret"


async def test_weak_new_kdf_parameters_are_rejected(api_factory: ApiFactory) -> None:
    async with api_factory(kdf_min_time_cost=2) as api:
        await api.register(kdf=KdfParams(time_cost=2, memory_kib=8, parallelism=1))
        token = (await api.login()).json()["access_token"]
        payload = await _change_request(
            api, "alice@example.com", PASSWORD, NEW_PASSWORD, kdf=KdfParams(1, 8, 1)
        )
        response = await api.client.post(
            "/v1/auth/change-password", headers=api.auth(token), json=payload
        )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "kdf_too_weak"


async def test_password_change_requires_authentication(api: Api) -> None:
    await api.register()
    payload = await _change_request(api, "alice@example.com", PASSWORD, NEW_PASSWORD)
    assert (await api.client.post("/v1/auth/change-password", json=payload)).status_code == 401


async def test_files_stay_readable_after_a_password_change_through_the_sdk(api: Api) -> None:
    client = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
    await client.register("alice@example.com", PASSWORD)
    await client.login("alice@example.com", PASSWORD, "laptop", generate_device_keys())
    uploaded = await client.upload(b"survives a password change", "keep.txt")

    await client.change_password(PASSWORD, NEW_PASSWORD)

    fresh = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
    await fresh.login("alice@example.com", NEW_PASSWORD, "phone", generate_device_keys())
    downloaded = await fresh.download(uploaded.file_id)
    assert downloaded.data == b"survives a password change"
    assert downloaded.name == "keep.txt"
