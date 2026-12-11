"""Typed, environment-driven configuration.

Design rules:
- Required secrets have no defaults, so the application fails closed.
- Secrets are ``SecretStr`` and never appear in ``repr``/``str``/validation errors.
- Any secret ``X`` may be supplied as ``DISTRIBUTED_STORAGE_X`` or as a path in
  ``DISTRIBUTED_STORAGE_X_FILE`` (for Docker/Kubernetes mounted secrets).
  The plain variable wins when both are set.
"""

import os
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

ENV_PREFIX = "DISTRIBUTED_STORAGE_"

# Fields that may be loaded from a file referenced by DISTRIBUTED_STORAGE_<FIELD>_FILE.
FILE_SECRET_FIELDS: tuple[str, ...] = ("db_password", "kdf_fake_salt_key")

MIN_PROD_DB_PASSWORD_LENGTH = 16
MIN_PROD_FAKE_SALT_KEY_LENGTH = 32


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    # Required: no defaults (fail closed).
    env: Environment
    db_password: SecretStr

    service_name: str = "distributed-storage-api"
    log_level: LogLevel = LogLevel.INFO

    db_host: str = "localhost"
    db_port: int = Field(default=5432, ge=1, le=65535)
    db_name: str = "distributed_storage"
    db_user: str = "distributed_storage"
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=5, ge=0)
    db_connect_timeout: float = Field(default=5.0, gt=0)
    db_echo: bool = False

    readiness_timeout: float = Field(default=2.0, gt=0)
    alembic_config_path: Path = Path("alembic.ini")

    # Authentication and sessions (ADR-0011, D16, D17).
    allow_registration: bool = False
    session_ttl_minutes: int = Field(default=720, ge=1, le=43200)
    login_max_failures: int = Field(default=5, ge=1)
    login_lockout_base_seconds: int = Field(default=30, ge=1)
    login_lockout_max_seconds: int = Field(default=3600, ge=1)
    # Argon2id cost for the server-side verifier (defaults: RFC 9106 low-memory profile).
    argon2_time_cost: int = Field(default=3, ge=1)
    argon2_memory_cost_kib: int = Field(default=65536, ge=8)
    argon2_parallelism: int = Field(default=4, ge=1)

    # Account-key derivation (D19, D24). The server never runs the KDF: it stores the client's
    # parameters, enforces floors, and answers unknown accounts with deterministic fake values.
    kdf_fake_salt_key: SecretStr | None = None
    kdf_min_time_cost: int = Field(default=2, ge=1)
    kdf_min_memory_kib: int = Field(default=19456, ge=8)
    kdf_min_parallelism: int = Field(default=1, ge=1)
    kdf_default_time_cost: int = Field(default=3, ge=1)
    kdf_default_memory_kib: int = Field(default=65536, ge=8)
    kdf_default_parallelism: int = Field(default=4, ge=1)

    # Storage (D14, D15, D18).
    max_upload_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)
    blob_root: Path = Path("data/blobs")
    local_node_name: str = Field(default="local-1", min_length=1, max_length=64)
    node_failures_to_suspect: int = Field(default=2, ge=1)
    node_failures_to_down: int = Field(default=5, ge=1)
    node_successes_to_recover: int = Field(default=3, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _load_file_secrets(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        merged = dict(data)
        for name in FILE_SECRET_FIELDS:
            if merged.get(name) not in (None, ""):
                continue
            file_var = f"{ENV_PREFIX}{name.upper()}_FILE"
            path = os.environ.get(file_var)
            if not path:
                continue
            try:
                merged[name] = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                # Name the variable, never the file content.
                raise ValueError(f"cannot read the secret file referenced by {file_var}") from exc
        return merged

    @field_validator("kdf_fake_salt_key", mode="before")
    @classmethod
    def _empty_fake_salt_key_is_unset(cls, value: Any) -> Any:
        return None if value == "" else value

    @field_validator("db_password")
    @classmethod
    def _password_not_empty(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value():
            raise ValueError("must not be empty")
        return value

    @model_validator(mode="after")
    def _kdf_defaults_meet_the_floors(self) -> Self:
        if (
            self.kdf_default_time_cost < self.kdf_min_time_cost
            or self.kdf_default_memory_kib < self.kdf_min_memory_kib
            or self.kdf_default_parallelism < self.kdf_min_parallelism
        ):
            raise ValueError("kdf default parameters must meet the kdf minimums")
        return self

    @model_validator(mode="after")
    def _node_thresholds_are_ordered(self) -> Self:
        if self.node_failures_to_suspect > self.node_failures_to_down:
            raise ValueError("node_failures_to_suspect must not exceed node_failures_to_down")
        return self

    @model_validator(mode="after")
    def _production_guards(self) -> Self:
        if self.env is Environment.PROD:
            if (
                self.kdf_fake_salt_key is None
                or len(self.kdf_fake_salt_key.get_secret_value()) < MIN_PROD_FAKE_SALT_KEY_LENGTH
            ):
                raise ValueError(
                    f"kdf_fake_salt_key must be set (at least {MIN_PROD_FAKE_SALT_KEY_LENGTH} "
                    "characters) in prod"
                )
            if self.db_echo:
                raise ValueError("db_echo must be disabled in prod")
            if self.log_level is LogLevel.DEBUG:
                raise ValueError("log_level DEBUG is not allowed in prod")
            if len(self.db_password.get_secret_value()) < MIN_PROD_DB_PASSWORD_LENGTH:
                raise ValueError(
                    f"db_password must be at least {MIN_PROD_DB_PASSWORD_LENGTH} characters in prod"
                )
        return self

    @classmethod
    def load(cls, **overrides: Any) -> Self:
        """Build settings from the environment (the one place we instantiate)."""
        return cls(**overrides)

    @property
    def is_prod(self) -> bool:
        return self.env is Environment.PROD

    @property
    def database_url(self) -> URL:
        """SQLAlchemy URL (password included: do not log or print this object)."""
        return URL.create(
            "postgresql+asyncpg",
            username=self.db_user,
            password=self.db_password.get_secret_value(),
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )

    def with_database(self, name: str) -> Self:
        return self.model_copy(update={"db_name": name})


@lru_cache
def get_settings() -> Settings:
    return Settings.load()
