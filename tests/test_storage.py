"""Tests for recording path organization and device ID sanitization."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from blackboxmic.storage import open_recording_file, sanitize_device_id


def test_sanitize_device_id_valid() -> None:
    assert sanitize_device_id("galaxy-s22") == "galaxy-s22"
    assert sanitize_device_id("  pixel_8.pro  ") == "pixel_8.pro"


@pytest.mark.parametrize("bad_id", ["", "   ", ".", "..", "../etc", "a/b", "a\\b", "dev id"])
def test_sanitize_device_id_invalid(bad_id: str) -> None:
    with pytest.raises(ValueError):
        sanitize_device_id(bad_id)


def test_open_recording_file_layout_and_collisions(tmp_path: Path) -> None:
    started = datetime(2026, 12, 10, 21, 47, 15, tzinfo=timezone.utc)

    path1, f1 = open_recording_file(tmp_path, "galaxy-s22", started)
    f1.write(b"first")
    f1.close()

    assert path1 == tmp_path / "galaxy-s22" / "2026" / "12" / "10" / "21-47.opus"
    assert path1.read_bytes() == b"first"

    path2, f2 = open_recording_file(tmp_path, "galaxy-s22", started)
    f2.write(b"second")
    f2.close()

    assert path2 == tmp_path / "galaxy-s22" / "2026" / "12" / "10" / "21-47_1.opus"
    assert path1.read_bytes() == b"first"
    assert path2.read_bytes() == b"second"
