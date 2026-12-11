"""Reusable pydantic types for opaque, base64-encoded binary fields."""

import base64
import binascii
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field

from distributed_storage.formats import (
    FORMAT_VERSION,
    MAX_METADATA_BYTES,
    MIN_SEALED_BYTES,
    PUBLIC_KEY_BYTES,
    SALT_BYTES,
    WRAPPED_KEY_BYTES,
)


def decode_base64(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError("must be a base64 string")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("must be valid base64") from None


def encode_base64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _check_format_byte(value: bytes) -> bytes:
    if not value or value[0] != FORMAT_VERSION:
        raise ValueError("unsupported format version")
    return value


Base64Bytes = Annotated[bytes, BeforeValidator(decode_base64)]
SaltBytes = Annotated[
    bytes, BeforeValidator(decode_base64), Field(min_length=SALT_BYTES, max_length=SALT_BYTES)
]
PublicKeyBytes = Annotated[
    bytes,
    BeforeValidator(decode_base64),
    Field(min_length=PUBLIC_KEY_BYTES, max_length=PUBLIC_KEY_BYTES),
]
WrappedKeyBytes = Annotated[
    bytes,
    BeforeValidator(decode_base64),
    Field(min_length=WRAPPED_KEY_BYTES, max_length=WRAPPED_KEY_BYTES),
    AfterValidator(_check_format_byte),
]
SealedMetadataBytes = Annotated[
    bytes,
    BeforeValidator(decode_base64),
    Field(min_length=MIN_SEALED_BYTES, max_length=MAX_METADATA_BYTES),
    AfterValidator(_check_format_byte),
]
