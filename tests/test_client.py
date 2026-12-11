"""End-to-end test for streaming real ffmpeg Opus audio from client to server."""

import asyncio
from pathlib import Path
import shutil
import subprocess

import pytest

from blackboxmic.client import stream_audio
from blackboxmic.config import AppConfig, AuthConfig, ServerConfig, StorageConfig
from blackboxmic.server import BlackboxServer


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_client_streams_real_opus_tone_to_server(tmp_path: Path) -> None:
    config = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path,
            db_path=tmp_path / "test.db",
            flush_interval_seconds=0.2,
            time_separator="-",
        ),
        auth=AuthConfig(devices={"galaxy-s22": "test-token"}),
    )

    async def _run() -> Path:
        server = BlackboxServer(config)
        port = await server.start()
        try:
            recorded = await stream_audio(
                url=f"ws://127.0.0.1:{port}",
                device_id="galaxy-s22",
                token="test-token",
                mode="tone",
                bitrate_kbps=24,
                duration_seconds=1.0,
                abrupt=False,
            )
            return Path(recorded)
        finally:
            await server.stop()

    recorded_path = asyncio.run(_run())
    assert recorded_path.exists()

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name:format=duration",
            "-of",
            "default=noprint_wrappers=1",
            str(recorded_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "codec_name=opus" in probe.stdout
    duration_line = [line for line in probe.stdout.splitlines() if line.startswith("duration=")][0]
    duration = float(duration_line.split("=", 1)[1])
    assert 0.8 <= duration <= 1.2
