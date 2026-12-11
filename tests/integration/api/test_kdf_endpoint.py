import base64

from pydantic import SecretStr

from tests.integration.api.conftest import ApiFactory
from tests.integration.api.helpers import Api

SALT_KEY = SecretStr("a-stable-fake-salt-key-for-the-tests-0123456789")


async def test_known_accounts_get_their_stored_parameters(api: Api) -> None:
    payload = api.register_payload("known@example.com")
    await api.client.post("/v1/auth/register", json=payload)
    body = (await api.kdf_params("known@example.com")).json()
    assert body["scheme"] == "argon2id-hkdf-v1"
    assert body["salt"] == payload["kdf"]["salt"]
    assert (body["time_cost"], body["memory_kib"], body["parallelism"]) == (1, 8, 1)


async def test_unknown_accounts_get_a_deterministic_fake_with_the_same_shape(api: Api) -> None:
    await api.register("known@example.com")
    known = (await api.kdf_params("known@example.com")).json()
    first = (await api.kdf_params("ghost@example.com")).json()
    second = (await api.kdf_params("ghost@example.com")).json()
    other = (await api.kdf_params("phantom@example.com")).json()
    assert set(first) == set(known)
    assert first == second
    assert first["salt"] != other["salt"]
    assert len(base64.b64decode(first["salt"])) == 16
    assert first["salt"] != known["salt"]


async def test_the_fake_salt_is_stable_across_restarts_when_a_key_is_configured(
    api_factory: ApiFactory,
) -> None:
    async with api_factory(kdf_fake_salt_key=SALT_KEY) as first_run:
        first = (await first_run.kdf_params("ghost@example.com")).json()
    async with api_factory(kdf_fake_salt_key=SALT_KEY) as second_run:
        second = (await second_run.kdf_params("ghost@example.com")).json()
    assert first == second


async def test_legacy_accounts_look_like_unknown_ones(api: Api) -> None:
    await api.sql(
        "INSERT INTO users (email, auth_scheme, auth_verifier, kdf_salt) "
        "VALUES ('legacy@example.com', 'argon2id-secret-v1', 'verifier', NULL)"
    )
    body = (await api.kdf_params("legacy@example.com")).json()
    assert body["salt"] == (await api.kdf_params("legacy@example.com")).json()["salt"]
    assert body["time_cost"] == api.settings.kdf_default_time_cost


async def test_only_post_is_accepted_so_emails_stay_out_of_urls(api: Api) -> None:
    response = await api.client.get("/v1/auth/kdf-params?email=a@example.com")
    assert response.status_code == 405
