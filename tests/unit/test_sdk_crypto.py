import base64
import unicodedata
import uuid

import pytest

from distributed_storage.formats import SEALED_OVERHEAD, WRAPPED_KEY_BYTES
from distributed_storage.sdk.crypto import (
    CONTAINER_HEADER_BYTES,
    DecryptionError,
    DerivedKeys,
    KdfParams,
    aad_account_key,
    ciphertext_length,
    decrypt_content,
    derive_keys,
    encrypt_content,
    generate_device_keys,
    new_key,
    new_salt,
    open_metadata,
    open_sealed,
    seal,
    seal_metadata,
    unwrap_account_key,
    unwrap_file_key,
    wrap_account_key,
    wrap_file_key,
)

FAST = KdfParams(time_cost=1, memory_kib=8, parallelism=1)
SEGMENT_LOG2 = 10  # 1 KiB segments keep multi-segment tests small
SEGMENT = 1 << SEGMENT_LOG2
SEGMENT_CIPHERTEXT = SEGMENT + 12 + 16


def _ids() -> tuple[uuid.UUID, uuid.UUID]:
    return uuid.uuid4(), uuid.uuid4()


# -- key derivation -----------------------------------------------------------------------


def test_derivation_is_deterministic_and_splits_into_two_independent_keys() -> None:
    salt = new_salt()
    first = derive_keys("correct horse", salt, FAST)
    second = derive_keys("correct horse", salt, FAST)
    assert first == second
    assert len(first.kek_root) == 32
    assert len(first.auth_secret) == 43
    auth_bytes = base64.urlsafe_b64decode(first.auth_secret + "=")
    assert auth_bytes != first.kek_root  # domain separation: the server never sees the KEK


@pytest.mark.parametrize("change", ["password", "salt", "time_cost", "memory", "parallelism"])
def test_every_input_changes_both_derived_keys(change: str) -> None:
    salt = b"\x01" * 16
    base = derive_keys("pw-one", salt, KdfParams(1, 16, 1))
    variants = {
        "password": derive_keys("pw-two", salt, KdfParams(1, 16, 1)),
        "salt": derive_keys("pw-one", b"\x02" * 16, KdfParams(1, 16, 1)),
        "time_cost": derive_keys("pw-one", salt, KdfParams(2, 16, 1)),
        "memory": derive_keys("pw-one", salt, KdfParams(1, 32, 1)),
        "parallelism": derive_keys("pw-one", salt, KdfParams(1, 16, 2)),
    }
    other = variants[change]
    assert other.auth_secret != base.auth_secret
    assert other.kek_root != base.kek_root


def test_passwords_are_unicode_normalised() -> None:
    salt = new_salt()
    composed = unicodedata.normalize("NFC", "caf\u00e9")
    decomposed = unicodedata.normalize("NFD", "caf\u00e9")
    assert composed != decomposed
    assert derive_keys(composed, salt, FAST) == derive_keys(decomposed, salt, FAST)


def test_derived_keys_do_not_leak_through_repr() -> None:
    keys: DerivedKeys = derive_keys("pw", new_salt(), FAST)
    assert keys.auth_secret not in repr(keys)
    assert keys.kek_root.hex() not in repr(keys)


# -- sealing ------------------------------------------------------------------------------


def test_seal_round_trips_with_the_expected_overhead() -> None:
    key = new_key()
    sealed = seal(key, b"hello", b"context")
    assert len(sealed) == SEALED_OVERHEAD + 5
    assert sealed[0] == 1
    assert open_sealed(key, sealed, b"context") == b"hello"


def test_nonces_are_never_reused_across_seals() -> None:
    key = new_key()
    nonces = {seal(key, b"same", b"ctx")[1:13] for _ in range(200)}
    assert len(nonces) == 200


def test_the_wrong_key_or_context_fails_authentication() -> None:
    key = new_key()
    sealed = seal(key, b"secret", b"ctx")
    with pytest.raises(DecryptionError):
        open_sealed(new_key(), sealed, b"ctx")
    with pytest.raises(DecryptionError):
        open_sealed(key, sealed, b"other-ctx")


def test_any_modified_byte_is_detected() -> None:
    key = new_key()
    sealed = seal(key, b"secret value", b"ctx")
    for position in range(len(sealed)):
        tampered = bytearray(sealed)
        tampered[position] ^= 0x01
        with pytest.raises(DecryptionError):
            open_sealed(key, bytes(tampered), b"ctx")


@pytest.mark.parametrize("blob", [b"", b"\x01", b"\x01" + b"\x00" * 10, b"\x02" + b"\x00" * 60])
def test_malformed_sealed_values_are_rejected(blob: bytes) -> None:
    with pytest.raises(DecryptionError):
        open_sealed(new_key(), blob, b"ctx")


# -- key wrapping -------------------------------------------------------------------------


def test_account_key_wrap_has_the_size_the_server_checks() -> None:
    kek, account_key = new_key(), new_key()
    wrapped = wrap_account_key(kek, account_key)
    assert len(wrapped) == WRAPPED_KEY_BYTES
    assert unwrap_account_key(kek, wrapped) == account_key
    with pytest.raises(DecryptionError):
        unwrap_account_key(new_key(), wrapped)


def test_a_sealed_value_cannot_be_used_for_another_purpose() -> None:
    kek = new_key()
    file_id, version_id = _ids()
    as_file_key = wrap_file_key(kek, new_key(), file_id, version_id)
    with pytest.raises(DecryptionError):
        unwrap_account_key(kek, as_file_key)
    assert aad_account_key() != b"ds/v1/file-key"


def test_file_keys_are_bound_to_their_file_and_version() -> None:
    account_key, file_key = new_key(), new_key()
    file_id, version_id = _ids()
    wrapped = wrap_file_key(account_key, file_key, file_id, version_id)
    assert len(wrapped) == WRAPPED_KEY_BYTES
    assert unwrap_file_key(account_key, wrapped, file_id, version_id) == file_key
    with pytest.raises(DecryptionError):
        unwrap_file_key(account_key, wrapped, uuid.uuid4(), version_id)
    with pytest.raises(DecryptionError):
        unwrap_file_key(account_key, wrapped, file_id, uuid.uuid4())


def test_metadata_round_trips_and_is_bound_to_its_ids() -> None:
    key = new_key()
    file_id, version_id = _ids()
    sealed = seal_metadata(key, {"name": "a.txt", "size": 3}, file_id, version_id)
    assert open_metadata(key, sealed, file_id, version_id) == {"name": "a.txt", "size": 3}
    assert b"a.txt" not in sealed
    with pytest.raises(DecryptionError):
        open_metadata(key, sealed, file_id, uuid.uuid4())


# -- content container --------------------------------------------------------------------


@pytest.mark.parametrize(
    "size", [0, 1, SEGMENT - 1, SEGMENT, SEGMENT + 1, 3 * SEGMENT, 3 * SEGMENT + 7]
)
def test_content_round_trips_for_boundary_sizes(size: int) -> None:
    key, (file_id, version_id) = new_key(), _ids()
    plaintext = bytes(i % 251 for i in range(size))
    container = encrypt_content(key, plaintext, file_id, version_id, SEGMENT_LOG2)
    assert len(container) == ciphertext_length(size, SEGMENT_LOG2)
    assert decrypt_content(key, container, file_id, version_id) == plaintext


def test_the_container_does_not_contain_the_plaintext() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    marker = b"A-DISTINCTIVE-PLAINTEXT-MARKER" * 5
    container = encrypt_content(key, marker, file_id, version_id, SEGMENT_LOG2)
    assert marker[:20] not in container


def test_truncation_at_a_segment_boundary_is_detected() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    container = encrypt_content(key, b"x" * (3 * SEGMENT), file_id, version_id, SEGMENT_LOG2)
    cut = CONTAINER_HEADER_BYTES + 2 * SEGMENT_CIPHERTEXT
    with pytest.raises(DecryptionError):
        decrypt_content(key, container[:cut], file_id, version_id)


def test_truncation_inside_a_segment_and_appended_bytes_are_detected() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    container = encrypt_content(key, b"y" * (2 * SEGMENT + 10), file_id, version_id, SEGMENT_LOG2)
    with pytest.raises(DecryptionError):
        decrypt_content(key, container[:-1], file_id, version_id)
    with pytest.raises(DecryptionError):
        decrypt_content(key, container + b"\x00", file_id, version_id)


def test_reordering_segments_is_detected() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    container = encrypt_content(key, b"z" * (3 * SEGMENT), file_id, version_id, SEGMENT_LOG2)
    body = container[CONTAINER_HEADER_BYTES:]
    first, second = body[:SEGMENT_CIPHERTEXT], body[SEGMENT_CIPHERTEXT : 2 * SEGMENT_CIPHERTEXT]
    swapped = container[:CONTAINER_HEADER_BYTES] + second + first + body[2 * SEGMENT_CIPHERTEXT :]
    with pytest.raises(DecryptionError):
        decrypt_content(key, swapped, file_id, version_id)


def test_content_is_bound_to_its_file_and_version() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    container = encrypt_content(key, b"secret", file_id, version_id, SEGMENT_LOG2)
    with pytest.raises(DecryptionError):
        decrypt_content(key, container, uuid.uuid4(), version_id)
    with pytest.raises(DecryptionError):
        decrypt_content(key, container, file_id, uuid.uuid4())
    with pytest.raises(DecryptionError):
        decrypt_content(new_key(), container, file_id, version_id)


def test_header_tampering_is_detected() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    container = encrypt_content(key, b"secret", file_id, version_id, SEGMENT_LOG2)
    for position in range(CONTAINER_HEADER_BYTES):
        tampered = bytearray(container)
        tampered[position] ^= 0x01
        with pytest.raises(DecryptionError):
            decrypt_content(key, bytes(tampered), file_id, version_id)


def test_every_segment_uses_a_fresh_nonce() -> None:
    key, (file_id, version_id) = new_key(), _ids()
    container = encrypt_content(key, b"n" * (20 * SEGMENT), file_id, version_id, SEGMENT_LOG2)
    nonces = {container[CONTAINER_HEADER_BYTES + i * SEGMENT_CIPHERTEXT :][:12] for i in range(20)}
    assert len(nonces) == 20


def test_unsupported_segment_sizes_are_rejected_on_encrypt() -> None:
    with pytest.raises(ValueError):
        encrypt_content(new_key(), b"x", *_ids(), segment_log2=3)


# -- device keys --------------------------------------------------------------------------


def test_device_keys_have_32_byte_public_keys_and_round_trip() -> None:
    from distributed_storage.sdk.crypto import DeviceKeys

    keys = generate_device_keys()
    assert len(keys.ed25519_public_bytes) == 32
    assert len(keys.x25519_public_bytes) == 32
    ed_private, x_private = keys.private_bytes()
    restored = DeviceKeys.from_private_bytes(ed_private, x_private)
    assert restored.ed25519_public_bytes == keys.ed25519_public_bytes
    assert restored.x25519_public_bytes == keys.x25519_public_bytes
    other = generate_device_keys()
    assert other.ed25519_public_bytes != keys.ed25519_public_bytes
    assert ed_private.hex() not in repr(keys)
