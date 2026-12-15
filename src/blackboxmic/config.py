"""Configuration loader and validation for BlackboxMic."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import secrets
import tomllib


@dataclass(frozen=True)
class ServerConfig:
    """Network and WebSocket/HTTP server settings."""

    host: str = "127.0.0.1"
    port: int = 8765
    ping_interval_seconds: float = 20.0
    ping_timeout_seconds: float = 20.0


@dataclass(frozen=True)
class StorageConfig:
    """Recording storage, database, and Ogg flush settings."""

    recordings_dir: Path = Path("./recordings")
    db_path: Path = Path("./blackboxmic.db")
    updates_dir: Path = Path("./updates")
    flush_interval_seconds: float = 2.0
    max_segment_seconds: float = 1500.0
    time_separator: str = "-"
    encryption_key: str = ""


@dataclass(frozen=True)
class AuthConfig:
    """Static fallback device authentication settings."""

    devices: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PanelConfig:
    """Web management panel settings."""

    enabled: bool = True
    public_ws_url: str = "ws://127.0.0.1:8765"
    admin_username: str = "admin"
    admin_password: str = ""
    session_secret: str = ""


@dataclass(frozen=True)
class TranscriptionConfig:
    """Server-side Whisper transcription settings."""

    enabled: bool = False
    provider: str = "local"
    model_size: str = "medium"
    device: str = "cpu"
    compute_type: str = "int8"
    groq_api_key: str = ""
    groq_model: str = "whisper-large-v3-turbo"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-transcribe"


@dataclass(frozen=True)
class AppConfig:
    """Top-level BlackboxMic configuration."""

    server: ServerConfig = field(default_factory=ServerConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    panel: PanelConfig = field(default_factory=PanelConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)


def load_config(path: Path) -> AppConfig:
    """Load and validate a TOML configuration file."""
    with path.open("rb") as f:
        raw = tomllib.load(f)

    server_raw = raw.get("server", {})
    storage_raw = raw.get("storage", {})
    auth_raw = raw.get("auth", {})
    panel_raw = raw.get("panel", {})
    trans_raw = raw.get("transcription", {})

    port = int(server_raw.get("port", 8765))
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid server.port: {port}")

    flush_interval = float(storage_raw.get("flush_interval_seconds", 2.0))
    if flush_interval <= 0:
        raise ValueError(f"storage.flush_interval_seconds must be > 0, got {flush_interval}")

    time_separator = str(storage_raw.get("time_separator", "-"))
    if not time_separator or "/" in time_separator or "\\" in time_separator:
        raise ValueError(f"Invalid storage.time_separator: {time_separator!r}")

    devices_raw = auth_raw.get("devices", {})
    devices = {str(k): str(v) for k, v in devices_raw.items() if str(v)}

    session_secret = str(panel_raw.get("session_secret", "")).strip()

    return AppConfig(
        server=ServerConfig(
            host=str(server_raw.get("host", "127.0.0.1")),
            port=port,
            ping_interval_seconds=float(server_raw.get("ping_interval_seconds", 20.0)),
            ping_timeout_seconds=float(server_raw.get("ping_timeout_seconds", 20.0)),
        ),
        storage=StorageConfig(
            recordings_dir=Path(storage_raw.get("recordings_dir", "./recordings")),
            db_path=Path(storage_raw.get("db_path", "./blackboxmic.db")),
            updates_dir=Path(storage_raw.get("updates_dir", "./updates")),
            flush_interval_seconds=flush_interval,
            max_segment_seconds=float(storage_raw.get("max_segment_seconds", 1500.0)),
            time_separator=time_separator,
            encryption_key=str(storage_raw.get("encryption_key", "")).strip(),
        ),
        auth=AuthConfig(devices=devices),
        panel=PanelConfig(
            enabled=bool(panel_raw.get("enabled", True)),
            public_ws_url=str(panel_raw.get("public_ws_url", "ws://127.0.0.1:8765")).rstrip("/"),
            admin_username=str(panel_raw.get("admin_username", "admin")),
            admin_password=str(panel_raw.get("admin_password", "")),
            session_secret=session_secret,
        ),
        transcription=TranscriptionConfig(
            enabled=bool(trans_raw.get("enabled", False)),
            provider=str(trans_raw.get("provider", "local")).strip().lower(),
            model_size=str(trans_raw.get("model_size", "medium")),
            device=str(trans_raw.get("device", "cpu")),
            compute_type=str(trans_raw.get("compute_type", "int8")),
            groq_api_key=str(trans_raw.get("groq_api_key", "")).strip(),
            groq_model=str(trans_raw.get("groq_model", "whisper-large-v3-turbo")).strip(),
            gemini_api_key=str(trans_raw.get("gemini_api_key", "")).strip(),
            gemini_model=str(trans_raw.get("gemini_model", "gemini-3.5-transcribe")).strip(),
        ),
    )
