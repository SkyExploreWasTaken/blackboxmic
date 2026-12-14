"""Chunked AES-256-GCM encryption at rest for crash-safe recording streams."""

from __future__ import annotations

from pathlib import Path
import secrets
import struct
from typing import BinaryIO, Iterator

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_MAGIC = b"BBMENC01"
_SALT_LEN = 16
_NONCE_LEN = 12
_CHUNK_TARGET_BYTES = 64 * 1024


def parse_master_key(raw_key: str) -> bytes | None:
    """Parse a 64-char hex (32-byte) master key from config, or return None if empty."""
    cleaned = raw_key.strip()
    if not cleaned:
        return None
    key = bytes.fromhex(cleaned)
    if len(key) != 32:
        raise ValueError("storage.encryption_key must be a 64-character hex string (32 bytes)")
    return key


def _derive_file_key(master_key: bytes, file_salt: bytes) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=file_salt,
        info=b"blackboxmic-recording-v1",
    )
    return hkdf.derive(master_key)


def is_encrypted_file(path: Path) -> bool:
    """Return True if path begins with the BBMENC01 encrypted recording header."""
    try:
        with path.open("rb") as f:
            return f.read(len(_MAGIC)) == _MAGIC
    except OSError:
        return False


class EncryptedFileStream:
    """BinaryIO-compatible wrapper encrypting flushed chunks with AES-256-GCM."""

    def __init__(self, inner: BinaryIO, master_key: bytes) -> None:
        if len(master_key) != 32:
            raise ValueError("master_key must be 32 bytes")
        self._inner = inner
        self._file_salt = secrets.token_bytes(_SALT_LEN)
        self._aead = AESGCM(_derive_file_key(master_key, self._file_salt))
        self._counter = 0
        self._buf = bytearray()
        self._closed = False

        self._inner.write(_MAGIC + self._file_salt)
        self._inner.flush()

    def write(self, data: bytes | bytearray | memoryview) -> int:
        if self._closed:
            raise ValueError("I/O operation on closed file")
        raw = bytes(data)
        if not raw:
            return 0
        self._buf.extend(raw)
        while len(self._buf) >= _CHUNK_TARGET_BYTES:
            chunk = bytes(self._buf[:_CHUNK_TARGET_BYTES])
            del self._buf[:_CHUNK_TARGET_BYTES]
            self._write_encrypted_chunk(chunk)
        return len(raw)

    def _write_encrypted_chunk(self, plaintext: bytes) -> None:
        nonce = self._counter.to_bytes(_NONCE_LEN, "big")
        self._counter += 1
        aad = _MAGIC + nonce
        ct = self._aead.encrypt(nonce, plaintext, aad)
        self._inner.write(nonce + struct.pack("<I", len(ct)) + ct)

    def flush(self) -> None:
        if self._closed:
            return
        if self._buf:
            self._write_encrypted_chunk(bytes(self._buf))
            self._buf.clear()
        self._inner.flush()

    def fileno(self) -> int:
        return self._inner.fileno()

    def close(self) -> None:
        if self._closed:
            return
        self.flush()
        self._inner.close()
        self._closed = True


def iter_decrypted_chunks(
    path: Path,
    master_key: bytes,
    *,
    allow_truncated_tail: bool = False,
) -> Iterator[bytes]:
    """Decrypt and yield plaintext chunks from a BBMENC01 file."""
    with path.open("rb") as f:
        header = f.read(len(_MAGIC) + _SALT_LEN)
        if len(header) < len(_MAGIC) + _SALT_LEN or header[: len(_MAGIC)] != _MAGIC:
            raise ValueError("Not a valid BBMENC01 encrypted recording")
        file_salt = header[len(_MAGIC) :]
        aead = AESGCM(_derive_file_key(master_key, file_salt))

        expected_counter = 0
        while True:
            hdr = f.read(_NONCE_LEN + 4)
            if not hdr:
                break
            if len(hdr) < _NONCE_LEN + 4:
                if allow_truncated_tail:
                    break
                raise ValueError("Truncated chunk header")
            nonce = hdr[:_NONCE_LEN]
            (ct_len,) = struct.unpack("<I", hdr[_NONCE_LEN:])
            if nonce != expected_counter.to_bytes(_NONCE_LEN, "big"):
                raise ValueError("Unexpected chunk nonce sequence")
            ct = f.read(ct_len)
            if len(ct) < ct_len:
                if allow_truncated_tail:
                    break
                raise ValueError("Truncated encrypted chunk")
            yield aead.decrypt(nonce, ct, _MAGIC + nonce)
            expected_counter += 1


def decrypt_recording_bytes(
    path: Path,
    master_key: bytes,
    *,
    allow_truncated_tail: bool = True,
) -> bytes:
    """Decrypt a BBMENC01 recording file into plaintext Ogg/Opus bytes."""
    return b"".join(
        iter_decrypted_chunks(path, master_key, allow_truncated_tail=allow_truncated_tail)
    )
