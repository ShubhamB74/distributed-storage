"""Wire-format constants shared by the server (which only validates sizes) and the SDK.

The server never decrypts anything: it checks that opaque blobs have the expected shape.
"""

FORMAT_VERSION = 1

KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
SALT_BYTES = 16
PUBLIC_KEY_BYTES = 32

# A "sealed" blob is: version byte || nonce || AES-256-GCM ciphertext || tag.
SEALED_OVERHEAD = 1 + NONCE_BYTES + TAG_BYTES
WRAPPED_KEY_BYTES = SEALED_OVERHEAD + KEY_BYTES
MIN_SEALED_BYTES = SEALED_OVERHEAD
MAX_METADATA_BYTES = 65536

AUTH_SCHEME = "argon2id-hkdf-v1"
LEGACY_AUTH_SCHEME = "argon2id-secret-v1"
METADATA_FORMAT = "enc-v1"
