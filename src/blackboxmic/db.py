"""SQLite storage for enrolled devices, pairing codes, and hardware key verification."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from pathlib import Path
import secrets
import sqlite3

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import load_der_public_key

_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def hash_api_key(api_key: str) -> str:
    """Return hex SHA-256 digest of a device API key."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def verify_ecdsa_signature(
    public_key_b64: str,
    nonce_hex: str,
    signature_b64: str,
) -> bool:
    """Verify an ECDSA P-256 SHA-256 signature (DER or raw 64-byte r||s) over nonce_hex."""
    try:
        pub_der = base64.b64decode(public_key_b64, validate=True)
        pub_key = load_der_public_key(pub_der)
        if not isinstance(pub_key, ec.EllipticCurvePublicKey):
            return False

        sig_bytes = base64.b64decode(signature_b64, validate=True)
        if len(sig_bytes) == 64 and sig_bytes[0] != 0x30:
            r = int.from_bytes(sig_bytes[:32], "big")
            s = int.from_bytes(sig_bytes[32:], "big")
            sig_bytes = encode_dss_signature(r, s)

        pub_key.verify(sig_bytes, nonce_hex.encode("utf-8"), ec.ECDSA(SHA256()))
        return True
    except (ValueError, InvalidSignature, TypeError):
        return False


@dataclass(frozen=True)
class DeviceRecord:
    """Enrolled hardware-bound device record."""

    device_id: str
    custom_name: str
    os_version: str
    model: str
    public_key_b64: str
    api_key_hash: str
    revoked: bool
    created_at: str
    last_seen_at: str | None


@dataclass(frozen=True)
class PairingToken:
    """Short-lived panel pairing code."""

    code: str
    expires_at: str


class Database:
    """Thread-safe SQLite wrapper for BlackboxMic device management."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    custom_name TEXT NOT NULL,
                    os_version TEXT NOT NULL,
                    model TEXT NOT NULL,
                    public_key_b64 TEXT NOT NULL,
                    api_key_hash TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pairing_tokens (
                    code TEXT PRIMARY KEY,
                    expires_at TEXT NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                )
                """
            )

    def close(self) -> None:
        self._conn.close()

    def create_pairing_token(self, ttl_seconds: int = 300) -> PairingToken:
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
        with self._conn:
            for _ in range(10):
                code = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(6))
                try:
                    self._conn.execute(
                        "INSERT INTO pairing_tokens (code, expires_at, used) VALUES (?, ?, 0)",
                        (code, expires),
                    )
                    return PairingToken(code=code, expires_at=expires)
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("Failed to generate unique pairing code")

    def consume_pairing_token(self, code: str) -> bool:
        normalized = code.strip().upper()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn:
            cur = self._conn.execute(
                """
                UPDATE pairing_tokens
                SET used = 1
                WHERE code = ? AND used = 0 AND expires_at > ?
                """,
                (normalized, now_iso),
            )
            return cur.rowcount == 1

    def register_device(
        self,
        *,
        model: str,
        os_version: str,
        public_key_b64: str,
        custom_name: str | None = None,
    ) -> tuple[str, str]:
        """Register a new device with its hardware public key and return (device_id, api_key)."""
        # Validate public key format before storing.
        pub_der = base64.b64decode(public_key_b64, validate=True)
        pub_key = load_der_public_key(pub_der)
        if not isinstance(pub_key, ec.EllipticCurvePublicKey):
            raise ValueError("public_key must be an EC public key")

        device_id = f"bbm-{secrets.token_hex(4)}"
        api_key = secrets.token_urlsafe(32)
        now_iso = datetime.now(timezone.utc).isoformat()
        name = (custom_name or model or device_id).strip()[:64]

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO devices (
                    device_id, custom_name, os_version, model,
                    public_key_b64, api_key_hash, revoked, created_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    device_id,
                    name,
                    os_version.strip()[:64],
                    model.strip()[:64],
                    public_key_b64,
                    hash_api_key(api_key),
                    now_iso,
                    now_iso,
                ),
            )
        return device_id, api_key

    def get_device(self, device_id: str) -> DeviceRecord | None:
        row = self._conn.execute(
            "SELECT * FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()
        return self._row_to_device(row) if row else None

    def list_devices(self) -> list[DeviceRecord]:
        rows = self._conn.execute(
            "SELECT * FROM devices ORDER BY created_at DESC"
        ).fetchall()
        return [self._row_to_device(r) for r in rows]

    def verify_device_key(self, device_id: str, api_key: str) -> DeviceRecord | None:
        dev = self.get_device(device_id)
        if dev is None or dev.revoked or not api_key:
            return None
        if hmac.compare_digest(dev.api_key_hash, hash_api_key(api_key)):
            return dev
        return None

    def rename_device(self, device_id: str, custom_name: str) -> bool:
        cleaned = custom_name.strip()[:64]
        if not cleaned:
            return False
        with self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET custom_name = ? WHERE device_id = ?",
                (cleaned, device_id),
            )
            return cur.rowcount == 1

    def reset_device_key(self, device_id: str) -> str | None:
        api_key = secrets.token_urlsafe(32)
        with self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET api_key_hash = ?, revoked = 0 WHERE device_id = ?",
                (hash_api_key(api_key), device_id),
            )
            return api_key if cur.rowcount == 1 else None

    def set_device_revoked(self, device_id: str, revoked: bool) -> bool:
        with self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET revoked = ? WHERE device_id = ?",
                (1 if revoked else 0, device_id),
            )
            return cur.rowcount == 1

    def delete_device(self, device_id: str) -> bool:
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM devices WHERE device_id = ?", (device_id,)
            )
            return cur.rowcount == 1

    def touch_device_seen(self, device_id: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                "UPDATE devices SET last_seen_at = ? WHERE device_id = ?",
                (now_iso, device_id),
            )

    @staticmethod
    def _row_to_device(row: sqlite3.Row) -> DeviceRecord:
        return DeviceRecord(
            device_id=row["device_id"],
            custom_name=row["custom_name"],
            os_version=row["os_version"],
            model=row["model"],
            public_key_b64=row["public_key_b64"],
            api_key_hash=row["api_key_hash"],
            revoked=bool(row["revoked"]),
            created_at=row["created_at"],
            last_seen_at=row["last_seen_at"],
        )
