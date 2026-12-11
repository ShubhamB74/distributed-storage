"""phase 2: client-side key material columns

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-18

Adds the KDF parameters and wrapped account key to users and the wrapped file key to file
versions. Phase 1 accounts used a different authentication scheme and cannot be migrated
(ADR-0011): they are disabled here, not deleted. Reset the development database and blob
directory to remove their plaintext data.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("kdf_salt", sa.LargeBinary(), nullable=True))
    op.add_column("users", sa.Column("kdf_time_cost", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("kdf_memory_kib", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("kdf_parallelism", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("wrapped_account_key", sa.LargeBinary(), nullable=True))
    op.add_column("file_versions", sa.Column("wrapped_file_key", sa.LargeBinary(), nullable=True))

    op.execute(
        "UPDATE users SET status = 'disabled', updated_at = now() "
        "WHERE auth_scheme <> 'argon2id-hkdf-v1'"
    )

    op.create_check_constraint(
        op.f("ck_users_hkdf_scheme_has_key_material"),
        "users",
        "auth_scheme <> 'argon2id-hkdf-v1' OR ("
        "kdf_salt IS NOT NULL AND octet_length(kdf_salt) = 16 "
        "AND kdf_time_cost >= 1 AND kdf_memory_kib >= 8 AND kdf_parallelism >= 1 "
        "AND wrapped_account_key IS NOT NULL AND octet_length(wrapped_account_key) = 61)",
    )
    op.create_check_constraint(
        op.f("ck_file_versions_encrypted_has_wrapped_key"),
        "file_versions",
        "metadata_format <> 'enc-v1' OR ("
        "wrapped_file_key IS NOT NULL AND octet_length(wrapped_file_key) = 61)",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_file_versions_encrypted_has_wrapped_key"), "file_versions", type_="check"
    )
    op.drop_constraint(op.f("ck_users_hkdf_scheme_has_key_material"), "users", type_="check")
    op.drop_column("file_versions", "wrapped_file_key")
    op.drop_column("users", "wrapped_account_key")
    op.drop_column("users", "kdf_parallelism")
    op.drop_column("users", "kdf_memory_kib")
    op.drop_column("users", "kdf_time_cost")
    op.drop_column("users", "kdf_salt")
