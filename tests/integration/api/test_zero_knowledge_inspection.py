"""D25: the server's database and blob store contain no plaintext, names, passwords or keys.

The test drives the real SDK, records every key it generates, then searches everything the
server persisted (all database tables, every blob file) and everything that crossed the wire
for those secrets. A positive control proves the search can find data when it is there.
"""

import base64
import json
import logging
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from distributed_storage.sdk import client as client_module
from distributed_storage.sdk.client import DistributedStorageClient
from distributed_storage.sdk.crypto import derive_keys, generate_device_keys
from tests.integration.api.conftest import ApiFactory
from tests.integration.api.helpers import FAST_KDF, Api

PASSWORD = "the-user's-very-secret-password-91"
NEW_PASSWORD = "the-user's-even-newer-secret-password-92"
PLAINTEXT_MARKER = b"TOP-SECRET-PLAINTEXT-MARKER-0f3a9c1d" * 40
FILE_NAME = "confidential-budget-2026-marker.xlsx"
MEDIA_TYPE = "application/x-confidential-marker"
EMAIL = "zk-user@example.com"


def _needles(raw: list[bytes], text: list[str]) -> list[tuple[str, bytes]]:
    """(label, bytes) search terms: raw, hex (as PostgreSQL renders bytea) and base64 forms."""
    found: list[tuple[str, bytes]] = []
    for index, raw_value in enumerate(raw):
        found.append((f"raw[{index}]", raw_value))
        found.append((f"hex[{index}]", raw_value.hex().encode()))
        found.append((f"b64[{index}]", base64.b64encode(raw_value)))
    for index, text_value in enumerate(text):
        found.append((f"text[{index}]", text_value.encode()))
    return found


async def _database_dump(api: Api) -> bytes:
    tables = [
        row[0]
        for row in await api.sql(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name <> 'alembic_version'"
        )
    ]
    parts: list[bytes] = []
    for table in tables:
        rows = await api.sql(f"SELECT row_to_json(t)::text FROM {table} t")  # noqa: S608
        parts.extend(str(row[0]).encode() for row in rows)
    return b"\n".join(parts)


def _blob_bytes(root: Path) -> bytes:
    return b"".join(path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file())


async def test_the_server_never_persists_or_receives_plaintext_or_keys(
    api_factory: ApiFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    generated: list[bytes] = []
    original: Callable[[], bytes] = client_module.__dict__["new_key"]

    def recording_new_key() -> bytes:
        key = original()
        generated.append(key)
        return key

    monkeypatch.setattr(client_module, "new_key", recording_new_key)

    async with api_factory(max_upload_bytes=1024 * 1024) as api:
        wire: list[bytes] = []

        async def capture(request: httpx.Request) -> None:
            await request.aread()
            headers = repr(request.headers).encode()
            wire.append(request.url.raw_path + b"\n" + request.content + b"\n" + headers)

        api.client.event_hooks["request"].append(capture)

        client = DistributedStorageClient(http=api.client, kdf=FAST_KDF)
        await client.register(EMAIL, PASSWORD)
        await client.login(EMAIL, PASSWORD, "laptop", generate_device_keys())
        await client.upload(PLAINTEXT_MARKER, FILE_NAME, MEDIA_TYPE)
        await client.upload(b"a second, different secret body " * 100, "second-" + FILE_NAME)
        await client.change_password(PASSWORD, NEW_PASSWORD)
        assert (await client.list_files())[0].name == FILE_NAME  # the owner can still read it

        # Recompute the derived secrets exactly as the client did, from the stored salt.
        salt_row = (await api.sql("SELECT kdf_salt FROM users"))[0][0]
        # After the password change the stored salt belongs to the NEW password; the old keys
        # were derived from the salt that was replaced, so recover it from the wire capture.
        old_register = next(
            json.loads(body.split(b"\n")[1]) for body in wire if b"/v1/auth/register" in body
        )
        old_salt = base64.b64decode(old_register["kdf"]["salt"])
        old_keys = derive_keys(PASSWORD, old_salt, FAST_KDF)
        new_keys = derive_keys(NEW_PASSWORD, bytes(salt_row), FAST_KDF)

        secrets_raw = [
            PLAINTEXT_MARKER,
            b"a second, different secret body ",
            old_keys.kek_root,
            new_keys.kek_root,
            *generated,
        ]
        secrets_text = [
            PASSWORD,
            NEW_PASSWORD,
            FILE_NAME,
            MEDIA_TYPE,
            old_keys.auth_secret,
            new_keys.auth_secret,
        ]
        assert len(generated) >= 3  # account key(s) and two file keys were really generated

        database = await _database_dump(api)
        blobs = _blob_bytes(api.settings.blob_root)
        traffic = b"\n".join(wire)
        logs = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records).encode()

        # Positive controls: the search does find data that is present.
        assert EMAIL.encode() in database  # emails are stored (D17), so this must be found
        assert len(blobs) > len(PLAINTEXT_MARKER)  # ciphertext is really on disk
        assert old_keys.auth_secret.encode() in traffic  # the capture really sees requests

        # The password itself must never cross the wire; the derived auth secret may.
        assert PASSWORD.encode() not in traffic
        assert NEW_PASSWORD.encode() not in traffic

        # Nothing sensitive in the database, the blob store or the logs.
        for label, needle in _needles(secrets_raw, secrets_text):
            assert needle not in database, f"database contains {label}"
            assert needle not in blobs, f"blob store contains {label}"
            assert needle not in logs, f"logs contain {label}"

        # Keys that must never reach the server in any form (even derived ones).
        for label, needle in _needles(
            [old_keys.kek_root, new_keys.kek_root, *generated],
            [],
        ):
            assert needle not in traffic, f"wire traffic contains {label}"
