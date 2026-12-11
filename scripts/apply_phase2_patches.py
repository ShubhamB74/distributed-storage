#!/usr/bin/env python3
"""Apply the small Phase 2 edits to files that already exist in your repository.

Idempotent. Run from the repository root:

    python3 scripts/apply_phase2_patches.py

Steps:
  1. pyproject.toml: add the `cryptography` and `httpx` runtime dependencies (the SDK needs them)
  2. tests/unit/test_db_conventions.py: expected migration head 0002 -> 0003
  3. .env.example and .env: document the optional DISTRIBUTED_STORAGE_KDF_FAKE_SALT_KEY
"""

import re
import sys
from pathlib import Path

ENV_BLOCK = """
# Phase 2: key for the deterministic fake KDF salts of unknown accounts. Optional in development
# (a random per-process key is used); REQUIRED, at least 32 characters, when ENV=prod.
# DISTRIBUTED_STORAGE_KDF_FAKE_SALT_KEY=
"""

results: list[tuple[str, str]] = []


def report(step: str, status: str) -> None:
    results.append((step, status))
    print(f"{status:<22} {step}")


def read(path: str) -> str | None:
    file = Path(path)
    return file.read_text(encoding="utf-8") if file.exists() else None


def write(path: str, text: str) -> None:
    Path(path).write_text(text, encoding="utf-8", newline="\n")


def patch_pyproject() -> None:
    step = "pyproject.toml (cryptography, httpx runtime dependencies)"
    text = read("pyproject.toml")
    if text is None:
        return report(step, "MANUAL ACTION NEEDED: file not found")
    match = re.search(r"^dependencies\s*=\s*\[(.*?)^\]", text, re.M | re.S)
    if match is None:
        return report(step, 'MANUAL ACTION NEEDED: add "cryptography>=43.0", "httpx>=0.27"')
    block = match.group(1)
    additions = [
        line
        for name, line in (("cryptography", '"cryptography>=43.0",'), ("httpx", '"httpx>=0.27",'))
        if not re.search(rf'"{name}[^"]*"', block)
    ]
    if not additions:
        return report(step, "already applied")
    indent = re.search(r'^([ \t]*)"', block, re.M)
    pad = indent.group(1) if indent else "    "
    insertion = "".join(f"{pad}{line}\n" for line in additions)
    end = match.end(1)
    write("pyproject.toml", text[:end] + insertion + text[end:])
    report(step, "applied")


def patch_head_test() -> None:
    step = "tests/unit/test_db_conventions.py (expected head 0003)"
    path = "tests/unit/test_db_conventions.py"
    text = read(path)
    if text is None:
        return report(step, "MANUAL ACTION NEEDED: file not found")
    if '== "0003"' in text:
        return report(step, "already applied")
    if '== "0002"' not in text:
        return report(step, 'MANUAL ACTION NEEDED: change the expected migration head to "0003"')
    write(path, text.replace('== "0002"', '== "0003"', 1))
    report(step, "applied")


def patch_env(path: str) -> None:
    step = f"{path} (optional KDF fake-salt key)"
    text = read(path)
    if text is None:
        return report(step, "skipped (file not present)")
    if "KDF_FAKE_SALT_KEY" in text:
        return report(step, "already applied")
    write(path, text.rstrip("\n") + "\n" + ENV_BLOCK)
    report(step, "applied")


def main() -> int:
    if not Path("pyproject.toml").exists():
        print("error: run from the repository root", file=sys.stderr)
        return 2
    patch_pyproject()
    patch_head_test()
    patch_env(".env.example")
    patch_env(".env")
    if any(status.startswith("MANUAL") for _, status in results):
        print("\nSome steps need manual action (see above).")
        return 1
    print("\nNext: uv lock && uv sync, then make fmt, make check, make db-up,")
    print("make test-integration.")
    print("Migration 0003 disables Phase 1 accounts. To drop their plaintext data in")
    print("development, reset the stack: docker compose down -v (and delete ./data if you")
    print("ran tests on the host).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
