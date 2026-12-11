import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from distributed_storage.api.types import SealedMetadataBytes, WrappedKeyBytes, encode_base64


class CreateFileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Client-generated so the ciphertext, wrapped key and metadata can bind to these IDs.
    file_id: uuid.UUID
    version_id: uuid.UUID
    metadata_format: Literal["enc-v1"]
    # AES-256-GCM sealed under the file key; opaque to the server.
    metadata_envelope: SealedMetadataBytes
    # The file key sealed under the user's account key; opaque to the server.
    wrapped_file_key: WrappedKeyBytes
    # Size in bytes of the ciphertext that will be uploaded.
    size_bytes: int = Field(ge=1)


class CreatedFileResponse(BaseModel):
    file_id: uuid.UUID
    version_id: uuid.UUID
    version_number: int
    size_bytes: int
    upload_path: str


class VersionOut(BaseModel):
    id: uuid.UUID
    version_number: int
    state: str
    size_bytes: int
    metadata_format: str
    metadata_envelope: str
    wrapped_file_key: str | None
    created_at: datetime
    committed_at: datetime | None


class FileOut(BaseModel):
    id: uuid.UUID
    current_version_id: uuid.UUID | None
    created_at: datetime
    versions: list[VersionOut]


class FileSummary(BaseModel):
    id: uuid.UUID
    current_version_id: uuid.UUID | None
    created_at: datetime
    current_version: VersionOut | None


class FileListResponse(BaseModel):
    items: list[FileSummary]
    next_after: uuid.UUID | None


class StoredResponse(BaseModel):
    file_id: uuid.UUID
    version_id: uuid.UUID
    state: str
    size_bytes: int
    sha256: str
    idempotent: bool


def encode_envelope(envelope: bytes) -> str:
    return encode_base64(envelope)
