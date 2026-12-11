"""KDF parameter handling (D19, D24).

The server never derives keys. It stores the parameters the client chose at registration,
enforces floors, and hands them back to the client before login. For unknown accounts it
returns a deterministic fake salt (an HMAC of the email under a server secret), so this
endpoint cannot be used to find out which accounts exist.
"""

import hashlib
import hmac
from dataclasses import dataclass

from distributed_storage.core.config import Settings
from distributed_storage.formats import SALT_BYTES


@dataclass(frozen=True, slots=True)
class KdfParameters:
    salt: bytes
    time_cost: int
    memory_kib: int
    parallelism: int


def fake_salt(key: bytes, email: str) -> bytes:
    return hmac.new(key, b"kdf-salt\x00" + email.encode("utf-8"), hashlib.sha256).digest()[
        :SALT_BYTES
    ]


def fake_parameters(key: bytes, email: str, settings: Settings) -> KdfParameters:
    return KdfParameters(
        salt=fake_salt(key, email),
        time_cost=settings.kdf_default_time_cost,
        memory_kib=settings.kdf_default_memory_kib,
        parallelism=settings.kdf_default_parallelism,
    )


def meets_floors(time_cost: int, memory_kib: int, parallelism: int, settings: Settings) -> bool:
    return (
        time_cost >= settings.kdf_min_time_cost
        and memory_kib >= settings.kdf_min_memory_kib
        and parallelism >= settings.kdf_min_parallelism
    )
