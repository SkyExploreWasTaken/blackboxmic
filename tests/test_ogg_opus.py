"""Tests for pure-Python Ogg/Opus framing and crash-safe flushing."""

from pathlib import Path
import shutil
import subprocess

import pytest

from blackboxmic.ogg_opus import OggOpusWriter, ogg_crc32, opus_packet_samples_48k

# Valid 20ms mono 48kHz Opus silence/comfort-noise packet (config=31, code=0).
OPUS_20MS_SILENCE = b"\xf8\xff\xfe"


def test_opus_packet_samples_48k() -> None:
    assert opus_packet_samples_48k(OPUS_20MS_SILENCE) == 960
    # config=31 (20ms), code=1 (2 frames)
    assert opus_packet_samples_48k(bytes([(31 << 3) | 1, 0x00])) == 1920
    # config=0 (10ms), code=3 (3 frames)
    assert opus_packet_samples_48k(bytes([(0 << 3) | 3, 3])) == 1440


def test_ogg_crc32_non_zero() -> None:
    assert ogg_crc32(b"") == 0
    assert ogg_crc32(b"OggS") != 0


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe not installed")
def test_ogg_opus_writer_valid_and_crash_safe(tmp_path: Path) -> None:
    out_file = tmp_path / "stream.opus"
    f = out_file.open("wb")
    writer = OggOpusWriter(f, channels=1, input_sample_rate=48000)

    # Write 50 packets (1.0 second) and flush without closing (simulating abrupt crash).
    for _ in range(50):
        writer.write_packet(OPUS_20MS_SILENCE)
    writer.flush(sync=True)

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,channels:format=duration",
            "-of",
            "default=noprint_wrappers=1",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "codec_name=opus" in probe.stdout
    assert "channels=1" in probe.stdout

    # Write another 25 packets (0.5s) and close cleanly.
    for _ in range(25):
        writer.write_packet(OPUS_20MS_SILENCE)
    writer.close()

    decode = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(out_file), "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert decode.stderr == ""
