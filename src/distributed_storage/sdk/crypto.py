"""Client-side cryptography (ADR-0011, D19-D23). Only established primitives, no custom schemes.

Key hierarchy:

    password --NFKC--> Argon2id(salt, cost) = master
    master --HKDF "auth"-->     auth_secret  (sent to the server as the login credential)
    master --HKDF "kek-root"--> kek_root     (never leaves the client)
    kek_root seals the random account key; the account key seals each random file key.

Primitives: Argon2id (argon2-cffi), HKDF-SHA256, AES-256-GCM, Ed25519 and X25519
(``cryptography``). Every AEAD call binds a context string and the relevant IDs as associated
data, so sealed values cannot be moved between purposes, files or versions.

Sealed blob: ``version(1) || nonce(12) || ciphertext || tag(16)``.
Content container ("DSC1"): 8-byte header, then segments of ``nonce(12) || ciphertext || tag``;
each segment's associated data binds header, file and version IDs, segment index and a final
flag, so reordering, truncation and cross-file substitution are detected.
"""

import base64
import json
import os
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Any, Self

from argon2 import Type
from argon2.low_level import hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from distributed_storage.formats import (
    FORMAT_VERSION,
    KEY_BYTES,
    NONCE_BYTES,
    SALT_BYTES,
    SEALED_OVERHEAD,
    TAG_BYTES,
)

LABEL_AUTH = b"distributed-storage/v1/auth"
LABEL_KEK_ROOT = b"distributed-storage/v1/kek-root"

CONTAINER_MAGIC = b"DSC1"
CIPHER_AES256GCM = 1
CONTAINER_HEADER_BYTES = 8
DEFAULT_SEGMENT_LOG2 = 16
MIN_SEGMENT_LOG2 = 10
MAX_SEGMENT_LOG2 = 24


class DecryptionError(Exception):
    """Authentication failed or the data is malformed: never return partial plaintext."""


@dataclass(frozen=True, slots=True)
class KdfParams:
    time_cost: int
    memory_kib: int
    parallelism: int


# RFC 9106 "low memory" profile, matching the server-side verifier defaults.
DEFAULT_KDF = KdfParams(time_cost=3, memory_kib=65536, parallelism=4)


@dataclass(frozen=True, slots=True)
class DerivedKeys:
    auth_secret: str = field(repr=False)
    kek_root: bytes = field(repr=False)


def new_key() -> bytes:
    return os.urandom(KEY_BYTES)


def new_salt() -> bytes:
    return os.urandom(SALT_BYTES)


def _hkdf(master: bytes, label: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=None, info=label).derive(master)


def derive_keys(password: str, salt: bytes, params: KdfParams) -> DerivedKeys:
    """Stretch the password (NFKC-normalised) and split the result into two independent keys."""
    master = hash_secret_raw(
        secret=unicodedata.normalize("NFKC", password).encode("utf-8"),
        salt=salt,
        time_cost=params.time_cost,
        memory_cost=params.memory_kib,
        parallelism=params.parallelism,
        hash_len=KEY_BYTES,
        type=Type.ID,
    )
    auth = _hkdf(master, LABEL_AUTH)
    return DerivedKeys(
        auth_secret=base64.urlsafe_b64encode(auth).rstrip(b"=").decode("ascii"),
        kek_root=_hkdf(master, LABEL_KEK_ROOT),
    )


# -- sealing ---------------------------------------------------------------------------------


def seal(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return bytes([FORMAT_VERSION]) + nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def open_sealed(key: bytes, sealed: bytes, aad: bytes) -> bytes:
    if len(sealed) < SEALED_OVERHEAD or sealed[0] != FORMAT_VERSION:
        raise DecryptionError("malformed sealed value")
    nonce = sealed[1 : 1 + NONCE_BYTES]
    try:
        return AESGCM(key).decrypt(nonce, sealed[1 + NONCE_BYTES :], aad)
    except InvalidTag:
        raise DecryptionError("authentication failed") from None


def aad_account_key() -> bytes:
    return b"ds/v1/account-key"


def aad_file_key(file_id: uuid.UUID, version_id: uuid.UUID) -> bytes:
    return b"ds/v1/file-key" + file_id.bytes + version_id.bytes


def aad_metadata(file_id: uuid.UUID, version_id: uuid.UUID) -> bytes:
    return b"ds/v1/metadata" + file_id.bytes + version_id.bytes


def wrap_account_key(kek_root: bytes, account_key: bytes) -> bytes:
    return seal(kek_root, account_key, aad_account_key())


def unwrap_account_key(kek_root: bytes, wrapped: bytes) -> bytes:
    key = open_sealed(kek_root, wrapped, aad_account_key())
    if len(key) != KEY_BYTES:
        raise DecryptionError("unexpected account key length")
    return key


def wrap_file_key(
    account_key: bytes, file_key: bytes, file_id: uuid.UUID, version_id: uuid.UUID
) -> bytes:
    return seal(account_key, file_key, aad_file_key(file_id, version_id))


def unwrap_file_key(
    account_key: bytes, wrapped: bytes, file_id: uuid.UUID, version_id: uuid.UUID
) -> bytes:
    key = open_sealed(account_key, wrapped, aad_file_key(file_id, version_id))
    if len(key) != KEY_BYTES:
        raise DecryptionError("unexpected file key length")
    return key


def seal_metadata(
    file_key: bytes, metadata: dict[str, Any], file_id: uuid.UUID, version_id: uuid.UUID
) -> bytes:
    encoded = json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return seal(file_key, encoded, aad_metadata(file_id, version_id))


def open_metadata(
    file_key: bytes, sealed: bytes, file_id: uuid.UUID, version_id: uuid.UUID
) -> dict[str, Any]:
    raw = open_sealed(file_key, sealed, aad_metadata(file_id, version_id))
    try:
        decoded = json.loads(raw)
    except ValueError:
        raise DecryptionError("metadata is not valid JSON") from None
    if not isinstance(decoded, dict):
        raise DecryptionError("metadata has an unexpected shape")
    return decoded


# -- content container -----------------------------------------------------------------------


def _container_header(segment_log2: int) -> bytes:
    return CONTAINER_MAGIC + bytes([FORMAT_VERSION, CIPHER_AES256GCM, segment_log2, 0])


def _segment_aad(
    header: bytes, file_id: uuid.UUID, version_id: uuid.UUID, index: int, final: bool
) -> bytes:
    return (
        b"ds/v1/segment"
        + header
        + file_id.bytes
        + version_id.bytes
        + index.to_bytes(8, "big")
        + (b"\x01" if final else b"\x00")
    )


def ciphertext_length(plaintext_length: int, segment_log2: int = DEFAULT_SEGMENT_LOG2) -> int:
    """Exact container size for a plaintext length (needed before uploading)."""
    segment = 1 << segment_log2
    segments = max(1, -(-plaintext_length // segment))
    return CONTAINER_HEADER_BYTES + plaintext_length + segments * (NONCE_BYTES + TAG_BYTES)


def encrypt_content(
    file_key: bytes,
    plaintext: bytes,
    file_id: uuid.UUID,
    version_id: uuid.UUID,
    segment_log2: int = DEFAULT_SEGMENT_LOG2,
) -> bytes:
    if not MIN_SEGMENT_LOG2 <= segment_log2 <= MAX_SEGMENT_LOG2:
        raise ValueError("segment size out of range")
    segment = 1 << segment_log2
    header = _container_header(segment_log2)
    pieces = [plaintext[i : i + segment] for i in range(0, len(plaintext), segment)] or [b""]
    cipher = AESGCM(file_key)
    out = bytearray(header)
    for index, piece in enumerate(pieces):
        nonce = os.urandom(NONCE_BYTES)
        aad = _segment_aad(header, file_id, version_id, index, index == len(pieces) - 1)
        out += nonce + cipher.encrypt(nonce, piece, aad)
    return bytes(out)


def decrypt_content(
    file_key: bytes, container: bytes, file_id: uuid.UUID, version_id: uuid.UUID
) -> bytes:
    if len(container) < CONTAINER_HEADER_BYTES + NONCE_BYTES + TAG_BYTES:
        raise DecryptionError("container is too short")
    header = container[:CONTAINER_HEADER_BYTES]
    if (
        header[:4] != CONTAINER_MAGIC
        or header[4] != FORMAT_VERSION
        or header[5] != CIPHER_AES256GCM
        or header[7] != 0
    ):
        raise DecryptionError("unsupported container format")
    segment_log2 = header[6]
    if not MIN_SEGMENT_LOG2 <= segment_log2 <= MAX_SEGMENT_LOG2:
        raise DecryptionError("unsupported segment size")

    full_segment = NONCE_BYTES + (1 << segment_log2) + TAG_BYTES
    cipher = AESGCM(file_key)
    out = bytearray()
    offset = CONTAINER_HEADER_BYTES
    index = 0
    while offset < len(container):
        remaining = len(container) - offset
        take = min(full_segment, remaining)
        if take < NONCE_BYTES + TAG_BYTES:
            raise DecryptionError("truncated segment")
        nonce = container[offset : offset + NONCE_BYTES]
        body = container[offset + NONCE_BYTES : offset + take]
        aad = _segment_aad(header, file_id, version_id, index, remaining <= full_segment)
        try:
            out += cipher.decrypt(nonce, body, aad)
        except InvalidTag:
            raise DecryptionError("authentication failed") from None
        offset += take
        index += 1
    return bytes(out)


# -- device keys -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeviceKeys:
    """Per-device keypairs (D22): Ed25519 for signing, X25519 for key agreement."""

    ed25519_private: Ed25519PrivateKey = field(repr=False)
    x25519_private: X25519PrivateKey = field(repr=False)

    @property
    def ed25519_public_bytes(self) -> bytes:
        return self.ed25519_private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    @property
    def x25519_public_bytes(self) -> bytes:
        return self.x25519_private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    def private_bytes(self) -> tuple[bytes, bytes]:
        return (
            self.ed25519_private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()),
            self.x25519_private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()),
        )

    @classmethod
    def from_private_bytes(cls, ed25519: bytes, x25519: bytes) -> Self:
        return cls(
            ed25519_private=Ed25519PrivateKey.from_private_bytes(ed25519),
            x25519_private=X25519PrivateKey.from_private_bytes(x25519),
        )


def generate_device_keys() -> DeviceKeys:
    return DeviceKeys(
        ed25519_private=Ed25519PrivateKey.generate(),
        x25519_private=X25519PrivateKey.generate(),
    )
