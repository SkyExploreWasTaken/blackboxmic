"""Configuration loader and validation for BlackboxMic."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class ServerConfig:
    """Network and WebSocket server settings."""

    host: str = "127.0.0.1"
    port: int = 8765
    ping_interval_seconds: float = 20.0
    ping_timeout_seconds: float = 20.0


@dataclass(frozen=True)
class StorageConfig:
    """Recording storage and Ogg flush settings."""

    recordings_dir: Path = Path("./recordings")
    flush_interval_seconds: float = 2.0
    time_separator: str = "-"


@dataclass(frozen=True)
class AuthConfig:
    """Device authentication settings."""

    devices: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AppConfig:
    """Top-level BlackboxMic configuration."""

    server: ServerConfig = field(default_factory=ServerConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)


def load_config(path: Path) -> AppConfig:
    """Load and validate a TOML configuration file."""
    with path.open("rb") as f:
        raw = tomllib.load(f)

    server_raw = raw.get("server", {})
    storage_raw = raw.get("storage", {})
    auth_raw = raw.get("auth", {})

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

    return AppConfig(
        server=ServerConfig(
            host=str(server_raw.get("host", "127.0.0.1")),
            port=port,
            ping_interval_seconds=float(server_raw.get("ping_interval_seconds", 20.0)),
            ping_timeout_seconds=float(server_raw.get("ping_timeout_seconds", 20.0)),
        ),
        storage=StorageConfig(
            recordings_dir=Path(storage_raw.get("recordings_dir", "./recordings")),
            flush_interval_seconds=flush_interval,
            time_separator=time_separator,
        ),
        auth=AuthConfig(devices=devices),
    )
