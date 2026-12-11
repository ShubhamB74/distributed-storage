"""Shared helpers for API integration tests (imported as tests.integration.api.helpers)."""

import base64
import json
import os
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from distributed_storage.core.config import Settings
from distributed_storage.sdk.crypto import (
    DeviceKeys,
    KdfParams,
    derive_keys,
    generate_device_keys,
    new_key,
    new_salt,
    unwrap_account_key,
    wrap_account_key,
)
from distributed_storage.storage.base import BlobInfo, NodeHealth, PutResult
from distributed_storage.storage.errors import StorageUnavailableError
from distributed_storage.storage.local import LocalBlobStorage

PASSWORD = "integration-test-password-2026"
# Minimal Argon2 cost keeps the tests fast; the server floors are lowered to match.
FAST_KDF = KdfParams(time_cost=1, memory_kib=8, parallelism=1)


def b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def dummy_sealed(length: int) -> bytes:
    """Opaque bytes with a valid sealed-value shape (version byte 1): the server cannot tell."""
    return b"\x01" + os.urandom(length - 1)


@dataclass
class Api:
    client: httpx.AsyncClient
    app: FastAPI
    settings: Settings
    engine: AsyncEngine
    device_keys: dict[str, DeviceKeys] = field(default_factory=dict)
    account_keys: dict[str, bytes] = field(default_factory=dict)  # bearer token -> account key
    last_auth_secret: str | None = None

    @staticmethod
    def auth(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def keys_for(self, device: str) -> DeviceKeys:
        if device not in self.device_keys:
            self.device_keys[device] = generate_device_keys()
        return self.device_keys[device]

    # -- accounts ---------------------------------------------------------------------------

    def register_payload(
        self, email: str = "alice@example.com", password: str = PASSWORD, kdf: KdfParams = FAST_KDF
    ) -> dict[str, Any]:
        salt = new_salt()
        keys = derive_keys(password, salt, kdf)
        self.last_auth_secret = keys.auth_secret
        return {
            "email": email,
            "auth_secret": keys.auth_secret,
            "kdf": {
                "salt": b64(salt),
                "time_cost": kdf.time_cost,
                "memory_kib": kdf.memory_kib,
                "parallelism": kdf.parallelism,
            },
            "wrapped_account_key": b64(wrap_account_key(keys.kek_root, new_key())),
        }

    async def register(
        self, email: str = "alice@example.com", password: str = PASSWORD, kdf: KdfParams = FAST_KDF
    ) -> httpx.Response:
        return await self.client.post(
            "/v1/auth/register", json=self.register_payload(email, password, kdf)
        )

    async def kdf_params(self, email: str) -> httpx.Response:
        return await self.client.post("/v1/auth/kdf-params", json={"email": email})

    async def login(
        self, email: str = "alice@example.com", password: str = PASSWORD, device: str = "laptop"
    ) -> httpx.Response:
        params = (await self.kdf_params(email)).json()
        keys = derive_keys(
            password,
            base64.b64decode(params["salt"]),
            KdfParams(params["time_cost"], params["memory_kib"], params["parallelism"]),
        )
        self.last_auth_secret = keys.auth_secret
        device_keys = self.keys_for(device)
        response = await self.client.post(
            "/v1/auth/login",
            json={
                "email": email,
                "auth_secret": keys.auth_secret,
                "device_name": device,
                "ed25519_public_key": b64(device_keys.ed25519_public_bytes),
                "x25519_public_key": b64(device_keys.x25519_public_bytes),
            },
        )
        if response.status_code == 200:
            body = response.json()
            self.account_keys[body["access_token"]] = unwrap_account_key(
                keys.kek_root, base64.b64decode(body["wrapped_account_key"])
            )
        return response

    async def user_token(self, name: str = "alice", device: str = "laptop") -> str:
        """Register ``name@example.com`` (if new) and log in; returns the bearer token."""
        email = f"{name}@example.com"
        registered = await self.register(email)
        assert registered.status_code in (201, 409), registered.text
        response = await self.login(email, device=device)
        assert response.status_code == 200, response.text
        token = response.json()["access_token"]
        assert isinstance(token, str)
        return token

    # -- files (the server treats everything below as opaque bytes) --------------------------

    @staticmethod
    def create_payload(
        size: int,
        *,
        file_id: uuid.UUID | None = None,
        version_id: uuid.UUID | None = None,
        envelope: bytes | None = None,
        wrapped_file_key: bytes | None = None,
    ) -> dict[str, Any]:
        return {
            "file_id": str(file_id or uuid.uuid4()),
            "version_id": str(version_id or uuid.uuid4()),
            "metadata_format": "enc-v1",
            "metadata_envelope": b64(envelope if envelope is not None else dummy_sealed(40)),
            "wrapped_file_key": b64(
                wrapped_file_key if wrapped_file_key is not None else dummy_sealed(61)
            ),
            "size_bytes": size,
        }

    async def create_file(self, token: str, size: int, **overrides: Any) -> httpx.Response:
        return await self.client.post(
            "/v1/files", headers=self.auth(token), json=self.create_payload(size, **overrides)
        )

    async def put_content(self, token: str, upload_path: str, data: bytes) -> httpx.Response:
        return await self.client.put(upload_path, headers=self.auth(token), content=data)

    async def upload(self, token: str, data: bytes) -> tuple[str, str]:
        """Create and upload opaque bytes (treated as ciphertext); returns (file_id, version_id)."""
        created = await self.create_file(token, len(data))
        assert created.status_code == 201, created.text
        body = created.json()
        stored = await self.put_content(token, body["upload_path"], data)
        assert stored.status_code == 200, stored.text
        return str(body["file_id"]), str(body["version_id"])

    # -- database ---------------------------------------------------------------------------

    async def sql(self, statement: str, **params: Any) -> list[tuple[Any, ...]]:
        async with self.engine.begin() as connection:
            result = await connection.execute(text(statement), params)
            return [tuple(row) for row in result] if result.returns_rows else []

    async def audit(self, action: str | None = None) -> list[tuple[Any, ...]]:
        """(action, outcome, actor_user_id, resource_id, details, request_id), oldest first."""
        columns = "action, outcome, actor_user_id, resource_id, details, request_id"
        if action is None:
            rows = await self.sql(f"SELECT {columns} FROM audit_events ORDER BY id")  # noqa: S608
        else:
            rows = await self.sql(
                f"SELECT {columns} FROM audit_events WHERE action = :action ORDER BY id",  # noqa: S608
                action=action,
            )
        # Raw text() queries may return JSONB as a string depending on the driver codecs.
        return [
            (*row[:4], json.loads(row[4]) if isinstance(row[4], str) else row[4], row[5])
            for row in rows
        ]


class FlakyNode:
    """Wraps a real node and fails operations on demand (fault injection)."""

    def __init__(self, inner: LocalBlobStorage) -> None:
        self.inner = inner
        self.fail_puts = 0
        self.fail_gets = 0

    async def put(self, key: str, data: bytes) -> PutResult:
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise StorageUnavailableError("simulated outage")
        return await self.inner.put(key, data)

    async def get(self, key: str) -> bytes:
        if self.fail_gets > 0:
            self.fail_gets -= 1
            raise StorageUnavailableError("simulated outage")
        return await self.inner.get(key)

    async def head(self, key: str) -> BlobInfo | None:
        return await self.inner.head(key)

    async def delete(self, key: str) -> bool:
        return await self.inner.delete(key)

    async def health(self) -> NodeHealth:
        return await self.inner.health()

    async def sweep_tmp(self, older_than_seconds: float) -> int:
        return await self.inner.sweep_tmp(older_than_seconds)
