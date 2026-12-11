"""Command-line client. Usage: python -m distributed_storage.sdk --help

The password is read from the terminal (or DS_PASSWORD for scripts) on every command that
needs the account key, because the account key is never stored on disk.
"""

import argparse
import asyncio
import base64
import getpass
import os
import socket
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

import httpx

from distributed_storage.sdk.client import DistributedStorageClient, SdkError
from distributed_storage.sdk.crypto import (
    DEFAULT_KDF,
    DecryptionError,
    DeviceKeys,
    KdfParams,
    generate_device_keys,
)
from distributed_storage.sdk.profile import (
    Profile,
    default_profile_path,
    load_profile,
    safe_filename,
    save_profile,
)

HttpFactory = Callable[[str], httpx.AsyncClient]
PasswordProvider = Callable[[str], str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ds", description="Distributed Storage client")
    commands = parser.add_subparsers(dest="command", required=True)

    register = commands.add_parser("register", help="create an account")
    register.add_argument("email")
    register.add_argument("--server", required=True)

    login = commands.add_parser("login", help="log in and register this device")
    login.add_argument("email")
    login.add_argument("--server", required=True)
    login.add_argument("--device", default=socket.gethostname())

    upload = commands.add_parser("upload", help="encrypt and upload a file")
    upload.add_argument("path", type=Path)
    upload.add_argument("--name")
    upload.add_argument("--media-type", default="application/octet-stream")

    commands.add_parser("ls", help="list your files")

    download = commands.add_parser("download", help="download and decrypt a file")
    download.add_argument("file_id", type=uuid.UUID)
    download.add_argument("--version", type=uuid.UUID)
    download.add_argument("-o", "--output", type=Path)
    download.add_argument("--force", action="store_true", help="overwrite an existing file")

    commands.add_parser("passwd", help="change your password (files are not re-encrypted)")
    commands.add_parser("logout", help="revoke this session and forget it locally")
    return parser


def _default_http(base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, timeout=30.0)


async def amain(
    argv: list[str],
    *,
    http_factory: HttpFactory = _default_http,
    password_provider: PasswordProvider = getpass.getpass,
    profile_path: Path | None = None,
    kdf: KdfParams = DEFAULT_KDF,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    stdout = out if out is not None else sys.stdout
    stderr = err if err is not None else sys.stderr
    args = build_parser().parse_args(argv)
    path = profile_path or default_profile_path()

    def ask(prompt: str) -> str:
        return os.environ.get("DS_PASSWORD") or password_provider(prompt)

    try:
        return await _run(args, path, http_factory, ask, kdf, stdout)
    except (SdkError, DecryptionError) as exc:
        print(f"error: {exc}", file=stderr)
        return 1


async def _run(
    args: argparse.Namespace,
    path: Path,
    http_factory: HttpFactory,
    ask: PasswordProvider,
    kdf: KdfParams,
    stdout: TextIO,
) -> int:
    command: str = args.command

    if command == "register":
        password = ask("Password: ")
        if ask("Repeat password: ") != password:
            raise SdkError("passwords do not match")
        async with DistributedStorageClient(http=http_factory(args.server), kdf=kdf) as client:
            user_id = await client.register(args.email, password)
        print(f"registered {args.email} ({user_id})", file=stdout)
        return 0

    if command == "login":
        existing = load_profile(path)
        reuse = (
            existing is not None
            and existing.base_url == args.server
            and existing.email == args.email
            and existing.device_name == args.device
        )
        if existing is not None and reuse:
            keys = DeviceKeys.from_private_bytes(
                base64.b64decode(existing.ed25519_private),
                base64.b64decode(existing.x25519_private),
            )
        else:
            keys = generate_device_keys()
        async with DistributedStorageClient(http=http_factory(args.server), kdf=kdf) as client:
            session = await client.login(args.email, ask("Password: "), args.device, keys)
        ed_private, x_private = keys.private_bytes()
        save_profile(
            path,
            Profile(
                base_url=args.server,
                email=args.email,
                device_name=args.device,
                ed25519_private=base64.b64encode(ed_private).decode("ascii"),
                x25519_private=base64.b64encode(x_private).decode("ascii"),
                token=session.token,
                device_id=str(session.device_id),
                expires_at=session.expires_at,
                wrapped_account_key=base64.b64encode(session.wrapped_account_key).decode("ascii"),
                kdf_salt=base64.b64encode(session.kdf_salt).decode("ascii"),
                kdf_time_cost=session.kdf.time_cost,
                kdf_memory_kib=session.kdf.memory_kib,
                kdf_parallelism=session.kdf.parallelism,
            ),
        )
        print(f"logged in as {args.email} on device {args.device}", file=stdout)
        return 0

    profile = load_profile(path)
    if profile is None or profile.token is None:
        raise SdkError("not logged in: run `ds login` first")

    async with DistributedStorageClient(http=http_factory(profile.base_url), kdf=kdf) as client:
        if command == "logout":
            await client.revoke_token(profile.token)
            # Keep the device keys: logging in again must present the same keys, because the
            # server pins a device name to its public keys.
            profile.token = None
            profile.device_id = None
            profile.expires_at = None
            profile.wrapped_account_key = None
            save_profile(path, profile)
            print("logged out", file=stdout)
            return 0

        if (
            profile.device_id is None
            or profile.expires_at is None
            or profile.wrapped_account_key is None
            or profile.kdf_salt is None
            or profile.kdf_time_cost is None
            or profile.kdf_memory_kib is None
            or profile.kdf_parallelism is None
        ):
            raise SdkError("the stored profile is incomplete: run `ds login` again")
        await client.restore_session(
            email=profile.email,
            password=ask("Password: "),
            token=profile.token,
            device_id=uuid.UUID(profile.device_id),
            expires_at=profile.expires_at,
            wrapped_account_key=base64.b64decode(profile.wrapped_account_key),
            salt=base64.b64decode(profile.kdf_salt),
            params=KdfParams(
                time_cost=profile.kdf_time_cost,
                memory_kib=profile.kdf_memory_kib,
                parallelism=profile.kdf_parallelism,
            ),
        )

        if command == "upload":
            data = args.path.read_bytes()
            result = await client.upload(
                data, args.name or args.path.name, media_type=args.media_type
            )
            print(f"{result.file_id} {result.version_id}", file=stdout)
            return 0

        if command == "ls":
            for entry in await client.list_files():
                label = entry.name if entry.name is not None else f"<{entry.error}>"
                size = "?" if entry.size is None else str(entry.size)
                print(f"{entry.file_id}  {size:>10}  {label}", file=stdout)
            return 0

        if command == "download":
            downloaded = await client.download(args.file_id, args.version)
            target: Path | None = args.output
            if target is None:
                name = safe_filename(downloaded.name)
                if name is None:
                    raise SdkError("the file has no usable name: pass --output")
                target = Path(name)
            if target.exists() and not args.force:
                raise SdkError(f"{target} already exists (use --force to overwrite)")
            target.write_bytes(downloaded.data)
            print(f"wrote {len(downloaded.data)} bytes to {target}", file=stdout)
            return 0

        if command == "passwd":
            old = ask("Current password: ")
            new = ask("New password: ")
            if ask("Repeat new password: ") != new:
                raise SdkError("passwords do not match")
            await client.change_password(old, new)
            changed = client.session
            if changed is not None:
                profile.wrapped_account_key = base64.b64encode(changed.wrapped_account_key).decode(
                    "ascii"
                )
                profile.kdf_salt = base64.b64encode(changed.kdf_salt).decode("ascii")
                profile.kdf_time_cost = changed.kdf.time_cost
                profile.kdf_memory_kib = changed.kdf.memory_kib
                profile.kdf_parallelism = changed.kdf.parallelism
                save_profile(path, profile)
            print(
                "password changed; other sessions were revoked (run `ds login` on other devices)",
                file=stdout,
            )
            return 0

    raise SdkError(f"unknown command {command!r}")


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(amain(sys.argv[1:] if argv is None else argv))
