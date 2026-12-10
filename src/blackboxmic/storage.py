"""Recording file path organization and safe file creation."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
from typing import BinaryIO

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def sanitize_device_id(device_id: str) -> str:
    """Validate and return a safe device_id for filesystem paths."""
    cleaned = device_id.strip()
    if not cleaned or cleaned in {".", ".."} or not _DEVICE_ID_RE.match(cleaned):
        raise ValueError(
            "Invalid device_id: must match [A-Za-z0-9._-]+ and not be '.' or '..'"
        )
    return cleaned


def open_recording_file(
    recordings_dir: Path,
    device_id: str,
    started_at: datetime,
    time_separator: str = "-",
    extension: str = "opus",
) -> tuple[Path, BinaryIO]:
    """Create and open a unique recording file at <root>/<device>/<YYYY>/<MM>/<DD>/<HH><sep><MM>.<ext>.

    Uses exclusive file creation (O_CREAT | O_EXCL) so concurrent streams or rapid
    reconnects within the same minute never overwrite an existing recording.
    """
    safe_device = sanitize_device_id(device_id)
    day_dir = (
        recordings_dir
        / safe_device
        / f"{started_at.year:04d}"
        / f"{started_at.month:02d}"
        / f"{started_at.day:02d}"
    )
    day_dir.mkdir(parents=True, exist_ok=True)

    base_name = f"{started_at.hour:02d}{time_separator}{started_at.minute:02d}"
    ext = extension.lstrip(".")

    for suffix in range(0, 1000):
        stem = base_name if suffix == 0 else f"{base_name}_{suffix}"
        candidate = day_dir / f"{stem}.{ext}"
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        except FileExistsError:
            continue
        return candidate, os.fdopen(fd, "wb")

    raise RuntimeError(f"Too many recording collisions in {day_dir} for {base_name}")
