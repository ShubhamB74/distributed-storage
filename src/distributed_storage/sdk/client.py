"""Async client for the Distributed Storage API.

All keys live here. The server only ever sees: an authentication secret derived from the
password, a sealed account key, sealed file keys, sealed metadata and ciphertext.
Authentication failures from the AEAD surface as ``DecryptionError``, never as partial data.
"""

import asyncio
import base64
import hashlib
import uuid
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

import httpx

from distributed_storage.sdk.crypto import (
    DEFAULT_KDF,
    DecryptionError,
    DeviceKeys,
    KdfParams,
    decrypt_content,
    derive_keys,
    encrypt_content,
    new_key,
    new_salt,
    open_metadata,
    seal_metadata,
    unwrap_account_key,
    unwrap_file_key,
    wrap_account_key,
    wrap_file_key,
)

__all__ = [
    "DecryptionError",
    "DistributedStorageClient",
    "DownloadedFile",
    "FileEntry",
    "SdkError",
    "Session",
    "UploadResult",
]


class SdkError(Exception):
    def __init__(
        self, message: str, *, status_code: int | None = None, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclass
class Session:
    email: str
    token: str = field(repr=False)
    device_id: uuid.UUID
    expires_at: str
    account_key: bytes = field(repr=False)
    wrapped_account_key: bytes = field(repr=False)
    kdf_salt: bytes
    kdf: KdfParams


@dataclass(frozen=True, slots=True)
class UploadResult:
    file_id: uuid.UUID
    version_id: uuid.UUID
    ciphertext_size: int


@dataclass(frozen=True, slots=True)
class FileEntry:
    file_id: uuid.UUID
    version_id: uuid.UUID | None
    name: str | None
    media_type: str | None
    size: int | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    file_id: uuid.UUID
    version_id: uuid.UUID
    name: str
    media_type: str
    data: bytes


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _kdf_from(body: dict[str, Any]) -> tuple[bytes, KdfParams]:
    return base64.b64decode(body["salt"]), KdfParams(
        time_cost=int(body["time_cost"]),
        memory_kib=int(body["memory_kib"]),
        parallelism=int(body["parallelism"]),
    )


class DistributedStorageClient:
    def __init__(
        self,
        base_url: str = "",
        *,
        http: httpx.AsyncClient | None = None,
        kdf: KdfParams = DEFAULT_KDF,
        timeout: float = 30.0,
    ) -> None:
        self._owns_http = http is None
        self._http = (
            http if http is not None else httpx.AsyncClient(base_url=base_url, timeout=timeout)
        )
        self._kdf = kdf
        self._session: Session | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    @property
    def session(self) -> Session | None:
        return self._session

    # -- transport --------------------------------------------------------------------------

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        params: dict[str, Any] | None = None,
        authenticated: bool = True,
        token: str | None = None,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        elif authenticated and self._session is not None:
            headers["Authorization"] = f"Bearer {self._session.token}"
        try:
            response = await self._http.request(
                method, path, json=json, content=content, params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise SdkError(f"request failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            code: str | None = None
            message = f"HTTP {response.status_code}"
            try:
                error = response.json()["error"]
                code, message = str(error["code"]), str(error["message"])
            except (ValueError, KeyError, TypeError):
                pass
            raise SdkError(message, status_code=response.status_code, code=code)
        return response

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._send(method, path, **kwargs)
        return response.json() if response.content else None

    def _require_session(self) -> Session:
        if self._session is None:
            raise SdkError("not logged in")
        return self._session

    # -- accounts ---------------------------------------------------------------------------

    async def register(self, email: str, password: str) -> uuid.UUID:
        salt = new_salt()
        keys = await asyncio.to_thread(derive_keys, password, salt, self._kdf)
        wrapped = wrap_account_key(keys.kek_root, new_key())
        body = await self._json(
            "POST",
            "/v1/auth/register",
            authenticated=False,
            json={
                "email": email,
                "auth_secret": keys.auth_secret,
                "kdf": {
                    "salt": _b64(salt),
                    "time_cost": self._kdf.time_cost,
                    "memory_kib": self._kdf.memory_kib,
                    "parallelism": self._kdf.parallelism,
                },
                "wrapped_account_key": _b64(wrapped),
            },
        )
        return uuid.UUID(body["user_id"])

    async def _fetch_kdf(self, email: str) -> tuple[bytes, KdfParams]:
        body = await self._json(
            "POST", "/v1/auth/kdf-params", authenticated=False, json={"email": email}
        )
        return _kdf_from(body)

    async def login(
        self, email: str, password: str, device_name: str, device_keys: DeviceKeys
    ) -> Session:
        salt, params = await self._fetch_kdf(email)
        keys = await asyncio.to_thread(derive_keys, password, salt, params)
        body = await self._json(
            "POST",
            "/v1/auth/login",
            authenticated=False,
            json={
                "email": email,
                "auth_secret": keys.auth_secret,
                "device_name": device_name,
                "ed25519_public_key": _b64(device_keys.ed25519_public_bytes),
                "x25519_public_key": _b64(device_keys.x25519_public_bytes),
            },
        )
        returned_salt, returned_params = _kdf_from(body["kdf"])
        if (returned_salt, returned_params) != (salt, params):  # password changed mid-login
            keys = await asyncio.to_thread(derive_keys, password, returned_salt, returned_params)
        return self._open_session(
            email=email,
            token=body["access_token"],
            device_id=uuid.UUID(body["device_id"]),
            expires_at=body["expires_at"],
            wrapped_account_key=base64.b64decode(body["wrapped_account_key"]),
            salt=returned_salt,
            params=returned_params,
            kek_root=keys.kek_root,
        )

    async def restore_session(
        self,
        *,
        email: str,
        password: str,
        token: str,
        device_id: uuid.UUID,
        expires_at: str,
        wrapped_account_key: bytes,
        salt: bytes,
        params: KdfParams,
    ) -> Session:
        """Rebuild a session from stored data; the password is needed to unwrap the account key."""
        keys = await asyncio.to_thread(derive_keys, password, salt, params)
        return self._open_session(
            email=email,
            token=token,
            device_id=device_id,
            expires_at=expires_at,
            wrapped_account_key=wrapped_account_key,
            salt=salt,
            params=params,
            kek_root=keys.kek_root,
        )

    def _open_session(
        self,
        *,
        email: str,
        token: str,
        device_id: uuid.UUID,
        expires_at: str,
        wrapped_account_key: bytes,
        salt: bytes,
        params: KdfParams,
        kek_root: bytes,
    ) -> Session:
        try:
            account_key = unwrap_account_key(kek_root, wrapped_account_key)
        except DecryptionError:
            raise SdkError("could not unlock the account key (wrong password?)") from None
        self._session = Session(
            email=email,
            token=token,
            device_id=device_id,
            expires_at=expires_at,
            account_key=account_key,
            wrapped_account_key=wrapped_account_key,
            kdf_salt=salt,
            kdf=params,
        )
        return self._session

    async def change_password(self, old_password: str, new_password: str) -> None:
        """Re-wrap the account key under a new password; files are not re-encrypted (D23)."""
        session = self._require_session()
        salt, params = await self._fetch_kdf(session.email)
        old_keys = await asyncio.to_thread(derive_keys, old_password, salt, params)
        new_salt_bytes = new_salt()
        new_keys = await asyncio.to_thread(derive_keys, new_password, new_salt_bytes, self._kdf)
        wrapped = wrap_account_key(new_keys.kek_root, session.account_key)
        await self._json(
            "POST",
            "/v1/auth/change-password",
            json={
                "current_auth_secret": old_keys.auth_secret,
                "new_auth_secret": new_keys.auth_secret,
                "kdf": {
                    "salt": _b64(new_salt_bytes),
                    "time_cost": self._kdf.time_cost,
                    "memory_kib": self._kdf.memory_kib,
                    "parallelism": self._kdf.parallelism,
                },
                "wrapped_account_key": _b64(wrapped),
            },
        )
        session.wrapped_account_key = wrapped
        session.kdf_salt = new_salt_bytes
        session.kdf = self._kdf

    async def logout(self) -> None:
        self._require_session()
        await self._send("POST", "/v1/auth/logout")
        self._session = None

    async def revoke_token(self, token: str) -> None:
        """Log out a stored token without needing the password (the account key is not used)."""
        await self._send("POST", "/v1/auth/logout", token=token)
        self._session = None

    # -- files ------------------------------------------------------------------------------

    async def upload(
        self, data: bytes, name: str, media_type: str = "application/octet-stream"
    ) -> UploadResult:
        session = self._require_session()
        file_id, version_id = uuid.uuid4(), uuid.uuid4()
        file_key = new_key()
        container = encrypt_content(file_key, data, file_id, version_id)
        envelope = seal_metadata(
            file_key,
            {"v": 1, "name": name, "media_type": media_type, "size": len(data)},
            file_id,
            version_id,
        )
        created = await self._json(
            "POST",
            "/v1/files",
            json={
                "file_id": str(file_id),
                "version_id": str(version_id),
                "metadata_format": "enc-v1",
                "metadata_envelope": _b64(envelope),
                "wrapped_file_key": _b64(
                    wrap_file_key(session.account_key, file_key, file_id, version_id)
                ),
                "size_bytes": len(container),
            },
        )
        await self._send("PUT", created["upload_path"], content=container)
        return UploadResult(file_id=file_id, version_id=version_id, ciphertext_size=len(container))

    def _open_version(
        self, file_id: uuid.UUID, version: dict[str, Any]
    ) -> tuple[bytes, dict[str, Any]]:
        session = self._require_session()
        version_id = uuid.UUID(version["id"])
        wrapped = version.get("wrapped_file_key")
        if wrapped is None:
            raise DecryptionError("this version has no wrapped file key")
        file_key = unwrap_file_key(
            session.account_key, base64.b64decode(wrapped), file_id, version_id
        )
        metadata = open_metadata(
            file_key, base64.b64decode(version["metadata_envelope"]), file_id, version_id
        )
        return file_key, metadata

    async def list_files(self) -> list[FileEntry]:
        entries: list[FileEntry] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100}
            if after is not None:
                params["after"] = after
            body = await self._json("GET", "/v1/files", params=params)
            for item in body["items"]:
                entries.append(self._entry(item))
            after = body["next_after"]
            if after is None:
                return entries

    def _entry(self, item: dict[str, Any]) -> FileEntry:
        file_id = uuid.UUID(item["id"])
        version = item["current_version"]
        if version is None:
            return FileEntry(file_id, None, None, None, None, error="no committed version")
        version_id = uuid.UUID(version["id"])
        try:
            _, metadata = self._open_version(file_id, version)
        except DecryptionError as exc:
            return FileEntry(file_id, version_id, None, None, None, error=str(exc))
        return FileEntry(
            file_id,
            version_id,
            str(metadata.get("name", "")),
            str(metadata.get("media_type", "")),
            int(metadata["size"]) if "size" in metadata else None,
        )

    async def download(
        self, file_id: uuid.UUID, version_id: uuid.UUID | None = None
    ) -> DownloadedFile:
        detail = await self._json("GET", f"/v1/files/{file_id}")
        wanted = str(version_id) if version_id is not None else detail["current_version_id"]
        if wanted is None:
            raise SdkError("this file has no committed version")
        version = next((v for v in detail["versions"] if v["id"] == wanted), None)
        if version is None:
            raise SdkError("version not found", status_code=404, code="not_found")
        response = await self._send("GET", f"/v1/files/{file_id}/versions/{wanted}/content")
        container = response.content
        if response.headers.get("x-content-sha256") != hashlib.sha256(container).hexdigest():
            raise SdkError("the downloaded bytes do not match the server's checksum")
        file_key, metadata = self._open_version(file_id, version)
        plaintext = decrypt_content(file_key, container, file_id, uuid.UUID(wanted))
        return DownloadedFile(
            file_id=file_id,
            version_id=uuid.UUID(wanted),
            name=str(metadata.get("name", "")),
            media_type=str(metadata.get("media_type", "")),
            data=plaintext,
        )
