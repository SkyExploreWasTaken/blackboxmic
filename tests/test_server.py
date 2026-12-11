"""End-to-end WebSocket server tests."""

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from blackboxmic.config import AppConfig, AuthConfig, ServerConfig, StorageConfig
from blackboxmic.server import BlackboxServer
from blackboxmic.version_compat import COMPAT_KEY

OPUS_20MS_SILENCE = b"\xf8\xff\xfe"


def _make_config(recordings_dir: Path) -> AppConfig:
    return AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=recordings_dir,
            db_path=recordings_dir / "test.db",
            flush_interval_seconds=0.1,
            time_separator="-",
        ),
        auth=AuthConfig(devices={"galaxy-s22": "secret-token"}),
    )


def test_server_rejects_unauthorized(tmp_path: Path) -> None:
    async def _run() -> None:
        server = BlackboxServer(_make_config(tmp_path))
        port = await server.start()
        try:
            async with connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": "galaxy-s22",
                            "token": "wrong-token",
                            "compat_key": COMPAT_KEY,
                        }
                    )
                )
                with pytest.raises(ConnectionClosed) as exc_info:
                    await ws.recv()
                assert exc_info.value.rcvd is not None
                assert exc_info.value.rcvd.code == 4001
        finally:
            await server.stop()

    asyncio.run(_run())


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe not installed")
def test_server_streams_and_handles_abrupt_disconnect(tmp_path: Path) -> None:
    async def _run() -> Path:
        server = BlackboxServer(_make_config(tmp_path))
        port = await server.start()
        try:
            started_at = datetime(2026, 12, 10, 22, 5, 0, tzinfo=timezone.utc)
            async with connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": "galaxy-s22",
                            "token": "secret-token",
                            "compat_key": COMPAT_KEY,
                            "channels": 1,
                            "sample_rate": 48000,
                            "started_at": started_at.isoformat(),
                        }
                    )
                )
                resp = json.loads(await ws.recv())
                assert resp["type"] == "started"
                recorded_path = Path(resp["path"])

                await ws.send(json.dumps({"type": "quality", "rtt_ms": 50, "dropped_frames": 0}))
                hint = json.loads(await ws.recv())
                assert hint["type"] == "bitrate_hint"
                assert hint["bitrate_bps"] == 24000

                for _ in range(30):
                    await ws.send(OPUS_20MS_SILENCE)

                await asyncio.sleep(0.15)
                # Exit context without sending "stop" to simulate abrupt disconnect.
            await asyncio.sleep(0.05)
            return recorded_path
        finally:
            await server.stop()

    recorded = asyncio.run(_run())
    assert recorded == tmp_path / "galaxy-s22" / "2026" / "12" / "10" / "22-05.opus"
    assert recorded.exists()

    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(recorded), "-f", "null", "-"],
        check=True,
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_server_rotates_recording_losslessly(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path,
            db_path=tmp_path / "test.db",
            flush_interval_seconds=0.1,
            max_segment_seconds=0.15,
            time_separator="-",
        ),
        auth=AuthConfig(devices={"galaxy-s22": "secret-token"}),
    )

    async def _run() -> None:
        server = BlackboxServer(cfg)
        port = await server.start()
        try:
            async with connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": "galaxy-s22",
                            "token": "secret-token",
                            "compat_key": COMPAT_KEY,
                        }
                    )
                )
                started = json.loads(await ws.recv())
                assert started["type"] == "started"

                for _ in range(4):
                    await ws.send(OPUS_20MS_SILENCE)
                    await asyncio.sleep(0.08)

                await ws.send(json.dumps({"type": "stop"}))
                await ws.recv()
        finally:
            await server.stop()

    asyncio.run(_run())
    opus_files = sorted(tmp_path.rglob("*.opus"))
    assert len(opus_files) >= 2
    for f in opus_files:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(f), "-f", "null", "-"],
            check=True,
        )


def test_server_rejects_version_mismatch_with_description(tmp_path: Path) -> None:
    async def _run() -> None:
        server = BlackboxServer(_make_config(tmp_path))
        port = await server.start()
        try:
            async with connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": "galaxy-s22",
                            "token": "secret-token",
                            "compat_key": "bbm-proto-old",
                            "client_version": "0.1.0-beta.1",
                        }
                    )
                )
                err = json.loads(await ws.recv())
                assert err["type"] == "error"
                assert err["code"] == "version_mismatch"
                assert COMPAT_KEY in err["message"]
                with pytest.raises(ConnectionClosed) as exc_info:
                    await ws.recv()
                assert exc_info.value.rcvd is not None
                assert exc_info.value.rcvd.code == 4002
        finally:
            await server.stop()

    asyncio.run(_run())
