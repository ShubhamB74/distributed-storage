import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from distributed_storage.api.types import PublicKeyBytes, SaltBytes, WrappedKeyBytes

_EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _normalise_email(value: str) -> str:
    normalised = value.strip().lower()
    if not _EMAIL_PATTERN.fullmatch(normalised):
        raise ValueError("invalid email address")
    return normalised


class KdfParametersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    salt: SaltBytes
    time_cost: int = Field(ge=1, le=64)
    memory_kib: int = Field(ge=8, le=4_194_304)
    parallelism: int = Field(ge=1, le=64)


class KdfParametersOut(BaseModel):
    scheme: str
    salt: str
    time_cost: int
    memory_kib: int
    parallelism: int


class KdfParametersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalise_email(value)


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    # Derived client-side from the password (HKDF label "auth"); never the password itself.
    auth_secret: str = Field(min_length=16, max_length=1024)
    kdf: KdfParametersIn
    # The random account key sealed under the password-derived KEK (HKDF label "kek-root").
    wrapped_account_key: WrappedKeyBytes

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalise_email(value)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    auth_secret: str = Field(min_length=16, max_length=1024)
    device_name: str = Field(min_length=1, max_length=64)
    ed25519_public_key: PublicKeyBytes
    x25519_public_key: PublicKeyBytes

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalise_email(value)

    @field_validator("device_name")
    @classmethod
    def _device_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("device name must not be blank")
        if any(ord(char) < 32 or ord(char) == 127 for char in stripped):
            raise ValueError("device name must not contain control characters")
        return stripped


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_auth_secret: str = Field(min_length=16, max_length=1024)
    new_auth_secret: str = Field(min_length=16, max_length=1024)
    kdf: KdfParametersIn
    wrapped_account_key: WrappedKeyBytes


class RegisterResponse(BaseModel):
    user_id: uuid.UUID


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_at: datetime
    device_id: uuid.UUID
    wrapped_account_key: str
    kdf: KdfParametersOut
