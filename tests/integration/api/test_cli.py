"""The command-line client against the real API (HTTP is routed in-process)."""

import io
from pathlib import Path

import pytest

from distributed_storage.sdk.cli import amain
from distributed_storage.sdk.profile import load_profile
from tests.integration.api.helpers import FAST_KDF, PASSWORD, Api

NEW_PASSWORD = "a-new-cli-test-password-2026"


class Passwords:
    """Answers password prompts: 'new' prompts get the new password, others the current one."""

    def __init__(self, current: str = PASSWORD, new: str = NEW_PASSWORD) -> None:
        self.current = current
        self.new = new

    def __call__(self, prompt: str) -> str:
        return self.new if "new" in prompt.lower() else self.current


async def _run(
    api: Api, tmp_path: Path, *args: str, passwords: Passwords | None = None
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await amain(
        list(args),
        http_factory=lambda _url: api.client,
        password_provider=passwords or Passwords(),
        profile_path=tmp_path / "profile.json",
        kdf=FAST_KDF,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def _no_password_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DS_PASSWORD", raising=False)


async def _login(api: Api, tmp_path: Path, device: str = "cli-box") -> None:
    registered, _, err = await _run(
        api, tmp_path, "register", "cli@example.com", "--server", "http://t"
    )
    assert registered == 0, err
    code, _, err = await _run(
        api, tmp_path, "login", "cli@example.com", "--server", "http://t", "--device", device
    )
    assert code == 0, err


async def test_full_command_line_flow(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    source = tmp_path / "hello.txt"
    source.write_bytes(b"hello from the command line")

    await _login(api, tmp_path)
    profile = load_profile(tmp_path / "profile.json")
    assert profile is not None
    assert profile.token is not None
    assert profile.device_name == "cli-box"

    code, out, err = await _run(api, tmp_path, "upload", str(source))
    assert code == 0, err
    file_id = out.split()[0]

    code, out, _ = await _run(api, tmp_path, "ls")
    assert code == 0
    assert "hello.txt" in out
    assert file_id in out

    target = work / "copy.txt"
    assert (await _run(api, tmp_path, "download", file_id, "-o", str(target)))[0] == 0
    assert target.read_bytes() == b"hello from the command line"

    code, _, err = await _run(api, tmp_path, "download", file_id, "-o", str(target))
    assert code == 1
    assert "already exists" in err
    assert (await _run(api, tmp_path, "download", file_id, "-o", str(target), "--force"))[0] == 0

    assert (await _run(api, tmp_path, "download", file_id))[0] == 0  # name from the metadata
    assert (work / "hello.txt").read_bytes() == b"hello from the command line"

    code, _, err = await _run(api, tmp_path, "passwd")
    assert code == 0, err
    changed = Passwords(current=NEW_PASSWORD)
    assert (await _run(api, tmp_path, "ls", passwords=changed))[0] == 0
    code, _, err = await _run(api, tmp_path, "ls")  # the old password no longer unlocks the key
    assert code == 1
    assert "could not unlock" in err

    assert (await _run(api, tmp_path, "logout", passwords=changed))[0] == 0
    code, _, err = await _run(api, tmp_path, "ls", passwords=changed)
    assert code == 1
    assert "not logged in" in err
    relogin, _, err = await _run(
        api,
        tmp_path,
        "login",
        "cli@example.com",
        "--server",
        "http://t",
        "--device",
        "cli-box",
        passwords=changed,
    )
    assert relogin == 0, err  # the same device keys are reused, so the server accepts them


async def test_a_wrong_password_fails_cleanly_and_saves_nothing(api: Api, tmp_path: Path) -> None:
    registered, _, err = await _run(
        api, tmp_path, "register", "cli@example.com", "--server", "http://t"
    )
    assert registered == 0, err
    code, _, err = await _run(
        api,
        tmp_path,
        "login",
        "cli@example.com",
        "--server",
        "http://t",
        passwords=Passwords(current="the wrong password"),
    )
    assert code == 1
    assert "invalid" in err
    assert not (tmp_path / "profile.json").exists()


async def test_mismatched_registration_passwords_are_refused_locally(
    api: Api, tmp_path: Path
) -> None:
    answers = iter(["first password value", "a different value"])
    out, err = io.StringIO(), io.StringIO()
    code = await amain(
        ["register", "cli@example.com", "--server", "http://t"],
        http_factory=lambda _url: api.client,
        password_provider=lambda _prompt: next(answers),
        profile_path=tmp_path / "profile.json",
        kdf=FAST_KDF,
        out=out,
        err=err,
    )
    assert code == 1
    assert "do not match" in err.getvalue()
    assert (await api.sql("SELECT count(*) FROM users"))[0][0] == 0


async def test_downloaded_names_cannot_escape_the_working_directory(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    source = tmp_path / "data.bin"
    source.write_bytes(b"payload")
    await _login(api, tmp_path)

    code, out, _ = await _run(api, tmp_path, "upload", str(source), "--name", "../../evil.txt")
    assert code == 0
    file_id = out.split()[0]
    assert (await _run(api, tmp_path, "download", file_id))[0] == 0
    assert (work / "evil.txt").read_bytes() == b"payload"
    assert not (tmp_path.parent / "evil.txt").exists()
