"""The SDK against the real API: everything the server stores is ciphertext it cannot open."""

import hashlib
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from distributed_storage.sdk.client import DistributedStorageClient, SdkError
from distributed_storage.sdk.crypto import (
    CONTAINER_HEADER_BYTES,
    DecryptionError,
    DeviceKeys,
    generate_device_keys,
)
from tests.integration.api.conftest import ApiFactory
from tests.integration.api.helpers import FAST_KDF, PASSWORD, Api

SEGMENT_CIPHERTEXT = 65536 + 12 + 16  # default 64 KiB segments


async def _signed_in(
    api: Api, email: str = "alice@example.com", device: str = "laptop"
) -> tuple[DistributedStorageClient, DeviceKeys]:
    client = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
    await client.register(email, PASSWORD)
    keys = generate_device_keys()
    await client.login(email, PASSWORD, device, keys)
    return client, keys


async def _tamper(api: Api, version_id: uuid.UUID, mutate: Callable[[bytes], bytes]) -> None:
    """Act as a malicious server: rewrite the stored blob AND the hash/length it records, so the
    server's own integrity check passes and only the client's authentication can catch it."""
    shard = (
        await api.sql(
            "SELECT p.id FROM shard_placements p JOIN stripes s ON s.id = p.stripe_id "
            "WHERE s.file_version_id = :version_id",
            version_id=version_id,
        )
    )[0][0]
    blob = api.settings.blob_root / "blobs" / str(shard)[:2] / str(shard)
    changed = mutate(blob.read_bytes())
    blob.write_bytes(changed)
    await api.sql(
        "UPDATE shard_placements SET content_hash = :hash, length = :length WHERE id = :id",
        hash=hashlib.sha256(changed).digest(),
        length=len(changed),
        id=shard,
    )


@pytest.mark.parametrize("size", [1, 65535, 65536, 65537, 200_000])
async def test_upload_then_download_round_trips_at_segment_boundaries(
    api_factory: ApiFactory, size: int
) -> None:
    async with api_factory(max_upload_bytes=1024 * 1024) as api:
        client, _ = await _signed_in(api)
        data = bytes((i * 7) % 256 for i in range(size))
        uploaded = await client.upload(data, "data.bin", "application/x-test")
        downloaded = await client.download(uploaded.file_id)
    assert downloaded.data == data
    assert downloaded.name == "data.bin"
    assert downloaded.media_type == "application/x-test"
    assert uploaded.ciphertext_size > size


async def test_listing_shows_decrypted_names_and_sizes(api: Api) -> None:
    client, _ = await _signed_in(api)
    await client.upload(b"first", "one.txt")
    await client.upload(b"second file", "two.txt")
    entries = await client.list_files()
    assert [(e.name, e.size) for e in entries] == [("one.txt", 5), ("two.txt", 11)]
    assert all(e.error is None for e in entries)


async def test_the_server_cannot_read_names_but_the_owner_can(api: Api) -> None:
    client, _ = await _signed_in(api)
    uploaded = await client.upload(b"hello", "very-secret-name.txt")
    token = client.session.token if client.session else ""
    detail = (await api.client.get(f"/v1/files/{uploaded.file_id}", headers=api.auth(token))).text
    assert "very-secret-name" not in detail
    assert (await client.list_files())[0].name == "very-secret-name.txt"


async def test_other_users_cannot_download_or_decrypt(api: Api) -> None:
    alice, _ = await _signed_in(api, "alice@example.com")
    bob, _ = await _signed_in(api, "bob@example.com")
    uploaded = await alice.upload(b"alice only", "private.txt")
    with pytest.raises(SdkError) as error:
        await bob.download(uploaded.file_id)
    assert error.value.status_code == 404
    assert await bob.list_files() == []


async def test_a_wrong_password_cannot_log_in(api: Api) -> None:
    client, _ = await _signed_in(api)
    other = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
    with pytest.raises(SdkError) as error:
        await other.login("alice@example.com", "wrong password", "phone", generate_device_keys())
    assert error.value.status_code == 401
    assert error.value.code == "invalid_credentials"
    assert client.session is not None


async def test_device_public_keys_reach_the_server(api: Api) -> None:
    _, keys = await _signed_in(api)
    row = (await api.sql("SELECT ed25519_public_key, x25519_public_key FROM devices"))[0]
    assert bytes(row[0]) == keys.ed25519_public_bytes
    assert bytes(row[1]) == keys.x25519_public_bytes


async def test_logout_revokes_the_session(api: Api) -> None:
    client, _ = await _signed_in(api)
    await client.logout()
    with pytest.raises(SdkError):
        await client.list_files()


async def test_a_stored_session_can_be_restored_with_the_password(api: Api) -> None:
    first, _ = await _signed_in(api)
    stored = first.session
    assert stored is not None
    await first.upload(b"persisted", "p.txt")

    second = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
    await second.restore_session(
        email=stored.email,
        password=PASSWORD,
        token=stored.token,
        device_id=stored.device_id,
        expires_at=stored.expires_at,
        wrapped_account_key=stored.wrapped_account_key,
        salt=stored.kdf_salt,
        params=stored.kdf,
    )
    assert [e.name for e in await second.list_files()] == ["p.txt"]

    third = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
    with pytest.raises(SdkError):
        await third.restore_session(
            email=stored.email,
            password="not the password",
            token=stored.token,
            device_id=stored.device_id,
            expires_at=stored.expires_at,
            wrapped_account_key=stored.wrapped_account_key,
            salt=stored.kdf_salt,
            params=stored.kdf,
        )


# -- a malicious or buggy server ----------------------------------------------------------


async def test_a_blob_changed_on_disk_is_caught_by_the_server_check(api: Api) -> None:
    client, _ = await _signed_in(api)
    uploaded = await client.upload(b"x" * 1000, "a.bin")
    shard = str((await api.sql("SELECT id FROM shard_placements"))[0][0])
    blob = api.settings.blob_root / "blobs" / shard[:2] / shard
    data = bytearray(blob.read_bytes())
    data[20] ^= 0xFF
    blob.write_bytes(bytes(data))  # the database hash is NOT updated
    with pytest.raises(SdkError) as error:
        await client.download(uploaded.file_id)
    assert error.value.status_code == 500


async def test_a_consistent_server_side_modification_is_caught_by_the_client(api: Api) -> None:
    client, _ = await _signed_in(api)
    uploaded = await client.upload(b"important" * 500, "a.bin")

    def flip(blob: bytes) -> bytes:
        changed = bytearray(blob)
        changed[CONTAINER_HEADER_BYTES + 20] ^= 0x01
        return bytes(changed)

    await _tamper(api, uploaded.version_id, flip)
    with pytest.raises(DecryptionError):
        await client.download(uploaded.file_id)


async def test_truncating_at_a_segment_boundary_is_caught_by_the_client(
    api_factory: ApiFactory,
) -> None:
    async with api_factory(max_upload_bytes=1024 * 1024) as api:
        client, _ = await _signed_in(api)
        uploaded = await client.upload(b"z" * 200_000, "big.bin")
        cut = CONTAINER_HEADER_BYTES + 2 * SEGMENT_CIPHERTEXT
        await _tamper(api, uploaded.version_id, lambda blob: blob[:cut])
        with pytest.raises(DecryptionError):
            await client.download(uploaded.file_id)


async def test_swapping_two_files_ciphertexts_is_caught_by_the_client(api: Api) -> None:
    client, _ = await _signed_in(api)
    first = await client.upload(b"A" * 300, "a.bin")
    second = await client.upload(b"B" * 300, "b.bin")
    second_shard = str(
        (
            await api.sql(
                "SELECT p.id FROM shard_placements p JOIN stripes s ON s.id = p.stripe_id "
                "WHERE s.file_version_id = :v",
                v=second.version_id,
            )
        )[0][0]
    )
    other_blob = (api.settings.blob_root / "blobs" / second_shard[:2] / second_shard).read_bytes()
    await _tamper(api, first.version_id, lambda _: other_blob)
    with pytest.raises(DecryptionError):
        await client.download(first.file_id)
    assert (await client.download(second.file_id)).data == b"B" * 300


async def test_a_modified_metadata_envelope_is_reported_per_file_not_fatally(api: Api) -> None:
    client, _ = await _signed_in(api)
    uploaded = await client.upload(b"data", "keep.txt")
    await client.upload(b"other", "other.txt")
    await api.sql(
        "UPDATE file_versions SET metadata_envelope = :bad WHERE id = :id",
        bad=b"\x01" + b"\x00" * 60,
        id=uploaded.version_id,
    )
    entries = {e.file_id: e for e in await client.list_files()}
    assert entries[uploaded.file_id].error is not None
    assert entries[uploaded.file_id].name is None
    assert [e.name for e in entries.values() if e.error is None] == ["other.txt"]


async def test_downloading_a_missing_file_raises_not_found(api: Api, tmp_path: Path) -> None:
    client, _ = await _signed_in(api)
    with pytest.raises(SdkError) as error:
        await client.download(uuid.uuid4())
    assert error.value.status_code == 404
