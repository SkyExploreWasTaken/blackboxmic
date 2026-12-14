"""Tests for chunked AES-256-GCM encryption at rest and playback/transcription."""

import asyncio
import json
from pathlib import Path
import secrets
import shutil
import subprocess

from aiohttp import ClientSession, CookieJar
from cryptography.exceptions import InvalidTag
import pytest
from websockets.asyncio.client import connect

from blackboxmic.config import (
    AppConfig,
    AuthConfig,
    PanelConfig,
    ServerConfig,
    StorageConfig,
    TranscriptionConfig,
)
from blackboxmic.crypto_io import (
    EncryptedFileStream,
    decrypt_recording_bytes,
    is_encrypted_file,
)
from blackboxmic.ogg_opus import OggOpusWriter
from blackboxmic.server import BlackboxServer
from blackboxmic.version_compat import COMPAT_KEY

OPUS_20MS_SILENCE = b"\xf8\xff\xfe"


def test_encrypted_stream_crash_recovery_and_wrong_key(tmp_path: Path) -> None:
    master_key = secrets.token_bytes(32)
    wrong_key = secrets.token_bytes(32)
    out_path = tmp_path / "rec.opus"

    raw_f = out_path.open("wb")
    enc = EncryptedFileStream(raw_f, master_key)
    writer = OggOpusWriter(enc, channels=1, input_sample_rate=48000)
    for _ in range(25):
        writer.write_packet(OPUS_20MS_SILENCE)
    writer.flush(sync=True)
    writer.close()

    disk_bytes = out_path.read_bytes()
    assert is_encrypted_file(out_path)
    assert disk_bytes.startswith(b"BBMENC01")
    assert b"OggS" not in disk_bytes
    assert b"OpusHead" not in disk_bytes

    # Simulate partial tail write from sudden crash
    out_path.write_bytes(disk_bytes + b"\x00\x01\x02\x03\x04")
    recovered = decrypt_recording_bytes(out_path, master_key, allow_truncated_tail=True)
    assert recovered.startswith(b"OggS")
    assert b"OpusHead" in recovered

    with pytest.raises(InvalidTag):
        decrypt_recording_bytes(out_path, wrong_key, allow_truncated_tail=True)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_encrypted_server_playback_and_transcriber_decode(tmp_path: Path) -> None:
    key_hex = secrets.token_hex(32)
    cfg = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path / "rec",
            db_path=tmp_path / "test.db",
            flush_interval_seconds=0.1,
            time_separator="-",
            encryption_key=key_hex,
        ),
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=PanelConfig(
            enabled=True,
            admin_username="admin",
            admin_password="pw",
            session_secret="sec",
        ),
        transcription=TranscriptionConfig(enabled=False),
    )

    async def _run() -> None:
        server = BlackboxServer(cfg)
        port = await server.start()
        base = f"http://127.0.0.1:{port}"
        try:
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": "dev1",
                            "token": "tok1",
                            "compat_key": COMPAT_KEY,
                        }
                    )
                )
                started = json.loads(await ws.recv())
                rec_path = Path(started["path"])
                rec_rel = rec_path.relative_to(cfg.storage.recordings_dir).as_posix()

                for _ in range(20):
                    await ws.send(OPUS_20MS_SILENCE)
                await ws.send(json.dumps({"type": "stop"}))
                await ws.recv()

            assert is_encrypted_file(rec_path)

            # Admin playback decrypts
            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as http:
                await http.post(f"{base}/login", data={"username": "admin", "password": "pw"})
                async with http.get(f"{base}/panel/recordings/{rec_rel}") as r:
                    assert r.status == 200
                    plain_admin = await r.read()
                    assert plain_admin.startswith(b"OggS")

                # Owning device playback decrypts
                async with http.get(
                    f"{base}/api/device/recordings/{rec_rel}",
                    headers={"X-Device-Id": "dev1", "Authorization": "Bearer tok1"},
                ) as r:
                    assert r.status == 200
                    plain_dev = await r.read()
                    assert plain_dev == plain_admin

            # Transcriber decodes encrypted recording to 16kHz float32 PCM
            pcm = server.transcriber._decode_audio_16k(rec_path)
            assert pcm.size > 0

            # Verify decrypted bytes decode cleanly in ffmpeg
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "null", "-"],
                input=plain_admin,
                check=True,
            )
        finally:
            await server.stop()

    asyncio.run(_run())
