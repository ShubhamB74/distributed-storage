"""Migration 0003: key-material columns, their constraints, and the legacy-account cutover."""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from distributed_storage.core.config import Settings
from distributed_storage.db.engine import create_engine

AlembicRunner = Callable[..., Awaitable[tuple[int, str, str]]]
SALT = b"\x01" * 16
WRAPPED = b"\x01" + b"\x02" * 60


@pytest_asyncio.fixture
async def engine(migrated_database: Settings) -> AsyncIterator[AsyncEngine]:
    created = create_engine(migrated_database)
    try:
        yield created
    finally:
        await created.dispose()


async def _run(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.begin() as connection:
        result = await connection.execute(text(sql), params)
        return result.scalar_one_or_none() if result.returns_rows else None


_NEW_USER = (
    "INSERT INTO users (email, auth_scheme, auth_verifier, kdf_salt, kdf_time_cost, "
    "kdf_memory_kib, kdf_parallelism, wrapped_account_key) "
    "VALUES (:email, :scheme, 'verifier', :salt, 1, 8, 1, :wrapped) RETURNING id"
)


async def test_a_complete_new_scheme_account_is_accepted(engine: AsyncEngine) -> None:
    user_id = await _run(
        engine,
        _NEW_USER,
        email="a@example.com",
        scheme="argon2id-hkdf-v1",
        salt=SALT,
        wrapped=WRAPPED,
    )
    assert isinstance(user_id, uuid.UUID)


@pytest.mark.parametrize(
    ("salt", "wrapped"),
    [(None, WRAPPED), (SALT, None), (b"\x01" * 15, WRAPPED), (SALT, b"\x01" * 60)],
)
async def test_the_new_scheme_requires_well_formed_key_material(
    engine: AsyncEngine, salt: bytes | None, wrapped: bytes | None
) -> None:
    with pytest.raises(IntegrityError):
        await _run(
            engine,
            _NEW_USER,
            email="a@example.com",
            scheme="argon2id-hkdf-v1",
            salt=salt,
            wrapped=wrapped,
        )


async def test_the_legacy_scheme_needs_no_key_material(engine: AsyncEngine) -> None:
    await _run(
        engine,
        "INSERT INTO users (email, auth_scheme, auth_verifier) "
        "VALUES ('legacy@example.com', 'argon2id-secret-v1', 'verifier')",
    )


async def _file(engine: AsyncEngine) -> uuid.UUID:
    owner = await _run(
        engine,
        "INSERT INTO users (email, auth_scheme, auth_verifier) "
        "VALUES ('o@example.com', 'argon2id-secret-v1', 'v') RETURNING id",
    )
    file_id = await _run(
        engine, "INSERT INTO files (owner_id) VALUES (:owner) RETURNING id", owner=owner
    )
    assert isinstance(file_id, uuid.UUID)
    return file_id


_VERSION = (
    "INSERT INTO file_versions (file_id, version_number, size_bytes, metadata_format, "
    "metadata_envelope, wrapped_file_key) "
    "VALUES (:file_id, :number, 10, :format, '\\x01', :wrapped)"
)


async def test_encrypted_versions_require_a_correctly_sized_wrapped_key(
    engine: AsyncEngine,
) -> None:
    file_id = await _file(engine)
    await _run(engine, _VERSION, file_id=file_id, number=1, format="enc-v1", wrapped=WRAPPED)
    for number, wrapped in ((2, None), (3, b"\x01" * 60)):
        with pytest.raises(IntegrityError):
            await _run(
                engine, _VERSION, file_id=file_id, number=number, format="enc-v1", wrapped=wrapped
            )


async def test_legacy_plaintext_versions_need_no_wrapped_key(engine: AsyncEngine) -> None:
    file_id = await _file(engine)
    await _run(engine, _VERSION, file_id=file_id, number=1, format="dev-plain-v0", wrapped=None)


async def test_the_migration_disables_legacy_accounts_without_deleting_them(
    temp_database: Settings, alembic: AlembicRunner
) -> None:
    code, _, err = await alembic(temp_database, "upgrade", "0002")
    assert code == 0, err
    engine = create_engine(temp_database)
    try:
        await _run(
            engine,
            "INSERT INTO users (email, auth_scheme, auth_verifier) "
            "VALUES ('legacy@example.com', 'argon2id-secret-v1', 'verifier')",
        )
        code, _, err = await alembic(temp_database, "upgrade", "head")
        assert code == 0, err
        status = await _run(engine, "SELECT status FROM users WHERE email = 'legacy@example.com'")
        assert status == "disabled"
    finally:
        await engine.dispose()


async def test_downgrading_removes_the_new_columns(
    migrated_database: Settings, alembic: AlembicRunner
) -> None:
    code, _, err = await alembic(migrated_database, "downgrade", "0002")
    assert code == 0, err
    engine = create_engine(migrated_database)
    try:
        columns = await _run(
            engine,
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
            "AND column_name IN ('kdf_salt', 'wrapped_account_key', 'wrapped_file_key')",
        )
    finally:
        await engine.dispose()
    assert columns == 0
