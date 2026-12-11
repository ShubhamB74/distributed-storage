"""Local CLI profile: server URL, device keys and the current session.

Honest limits: the device private keys and the bearer token are stored in a file protected only
by file-system permissions (0600). The password and the account key are never stored; the
wrapped account key is stored (it is useless without the password).
"""

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class Profile:
    base_url: str
    email: str
    device_name: str
    ed25519_private: str
    x25519_private: str
    token: str | None = None
    device_id: str | None = None
    expires_at: str | None = None
    wrapped_account_key: str | None = None
    kdf_salt: str | None = None
    kdf_time_cost: int | None = None
    kdf_memory_kib: int | None = None
    kdf_parallelism: int | None = None


def default_profile_path() -> Path:
    override = os.environ.get("DS_PROFILE")
    if override:
        return Path(override)
    return Path.home() / ".config" / "distributed-storage" / "profile.json"


def load_profile(path: Path) -> Profile | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return Profile(**data)


def save_profile(path: Path, profile: Profile) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(asdict(profile), indent=2).encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)
    if os.name == "posix":
        path.chmod(0o600)  # also tightens a pre-existing file


def delete_profile(path: Path) -> None:
    path.unlink(missing_ok=True)


def safe_filename(name: str) -> str | None:
    """Reduce an (untrusted, decrypted) name to a plain file name, or None if nothing is left."""
    base = os.path.basename(name.replace("\\", "/")).strip()
    if base in ("", ".", "..") or "\x00" in base:
        return None
    return base
