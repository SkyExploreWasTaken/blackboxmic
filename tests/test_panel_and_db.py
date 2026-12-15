"""Tests for SQLite device DB, ECDSA challenge auth, pairing API, and web panel."""

import asyncio
import base64
import json
from pathlib import Path

from aiohttp import ClientSession, CookieJar
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from blackboxmic.config import AppConfig, PanelConfig, ServerConfig, StorageConfig
from blackboxmic.server import BlackboxServer
from blackboxmic.version_compat import COMPAT_KEY

OPUS_20MS_SILENCE = b"\xf8\xff\xfe"


def _make_panel_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path / "rec",
            db_path=tmp_path / "test.db",
            updates_dir=tmp_path / "updates",
            flush_interval_seconds=0.1,
            time_separator="-",
        ),
        panel=PanelConfig(
            enabled=True,
            public_ws_url="ws://127.0.0.1:8765",
            admin_username="admin",
            admin_password="pw",
            session_secret="test-secret",
        ),
    )


def test_pairing_rename_and_ecdsa_websocket_auth(tmp_path: Path) -> None:
    priv_key = ec.generate_private_key(ec.SECP256R1())
    pub_b64 = base64.b64encode(
        priv_key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    ).decode("ascii")

    async def _run() -> None:
        server = BlackboxServer(_make_panel_config(tmp_path))
        port = await server.start()
        base = f"http://127.0.0.1:{port}"
        try:
            pair = server.db.create_pairing_token(ttl_seconds=300)

            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as http:
                # Pair device
                async with http.post(
                    f"{base}/api/pair",
                    json={
                        "code": pair.code,
                        "public_key": pub_b64,
                        "compat_key": COMPAT_KEY,
                        "model": "SM-S901B",
                        "os_version": "Android 15",
                    },
                ) as resp:
                    assert resp.status == 201
                    creds = await resp.json()
                    device_id = creds["device_id"]
                    api_key = creds["api_key"]

                # Pairing code cannot be reused
                async with http.post(
                    f"{base}/api/pair",
                    json={"code": pair.code, "public_key": pub_b64, "compat_key": COMPAT_KEY},
                ) as resp:
                    assert resp.status == 403

                # Rename device
                async with http.post(
                    f"{base}/api/device/rename",
                    json={
                        "device_id": device_id,
                        "api_key": api_key,
                        "custom_name": "My Galaxy S22",
                    },
                ) as resp:
                    assert resp.status == 200

                dev = server.db.get_device(device_id)
                assert dev is not None
                assert dev.custom_name == "My Galaxy S22"

                # Admin login + dashboard check
                async with http.post(
                    f"{base}/login",
                    data={"username": "admin", "password": "pw"},
                ) as resp:
                    assert resp.status == 200
                    html_text = await resp.text()
                    assert "My Galaxy S22" in html_text
                    assert "SM-S901B" in html_text

            # Connect over WebSocket with valid ECDSA signature
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": device_id,
                            "token": api_key,
                            "compat_key": COMPAT_KEY,
                        }
                    )
                )
                chal = json.loads(await ws.recv())
                assert chal["type"] == "challenge"
                sig = priv_key.sign(chal["nonce"].encode("utf-8"), ec.ECDSA(SHA256()))
                await ws.send(
                    json.dumps(
                        {
                            "type": "challenge_response",
                            "signature": base64.b64encode(sig).decode("ascii"),
                        }
                    )
                )
                started = json.loads(await ws.recv())
                assert started["type"] == "started"
                await ws.send(OPUS_20MS_SILENCE)
                await ws.send(json.dumps({"type": "stop"}))

            # Connect with invalid ECDSA signature -> rejected
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "start",
                            "device_id": device_id,
                            "token": api_key,
                            "compat_key": COMPAT_KEY,
                        }
                    )
                )
                chal = json.loads(await ws.recv())
                assert chal["type"] == "challenge"
                await ws.send(
                    json.dumps(
                        {
                            "type": "challenge_response",
                            "signature": base64.b64encode(b"bad-sig").decode("ascii"),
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


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_session_cookie_persists_across_server_restart(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path / "rec",
            db_path=tmp_path / "test.db",
        ),
        panel=PanelConfig(
            enabled=True,
            admin_username="admin",
            admin_password="pw",
            session_secret="",
        ),
    )

    async def _run() -> None:
        jar = CookieJar(unsafe=True)
        server1 = BlackboxServer(cfg)
        port1 = await server1.start()
        async with ClientSession(cookie_jar=jar) as http:
            async with http.post(
                f"http://127.0.0.1:{port1}/login",
                data={"username": "admin", "password": "pw"},
            ) as r:
                assert r.status == 200
        await server1.stop()

        server2 = BlackboxServer(cfg)
        port2 = await server2.start()
        try:
            async with ClientSession(cookie_jar=jar) as http:
                async with http.get(f"http://127.0.0.1:{port2}/", allow_redirects=False) as r:
                    assert r.status == 200
        finally:
            await server2.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_panel_live_controls_recording_playback_and_updates(tmp_path: Path) -> None:
    updates_dir = tmp_path / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    (updates_dir / "blackboxmic.apk").write_bytes(b"fake-apk-bytes")
    (updates_dir / "latest.json").write_text(
        json.dumps({"version_code": 2, "version_name": "0.1.0-beta.5", "apk_url": "/api/update/apk"}),
        encoding="utf-8",
    )

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=cfg.auth,
        panel=cfg.panel,
    )

    async def _run() -> None:
        from blackboxmic.config import AuthConfig

        server = BlackboxServer(
            AppConfig(
                server=cfg.server,
                storage=cfg.storage,
                auth=AuthConfig(devices={"dev1": "tok1"}),
                panel=cfg.panel,
            )
        )
        port = await server.start()
        base = f"http://127.0.0.1:{port}"
        try:
            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as http:
                # Update endpoints are public for the app
                async with http.get(f"{base}/api/update/latest") as r:
                    assert r.status == 200
                    assert (await r.json())["version_code"] == 2
                async with http.get(f"{base}/api/update/apk") as r:
                    assert r.status == 200
                    assert await r.read() == b"fake-apk-bytes"

                # Login to panel
                async with http.post(f"{base}/login", data={"username": "admin", "password": "pw"}) as r:
                    assert r.status == 200

                # Start live WS session and test pause/resume/force-stop from panel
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
                    assert started["type"] == "started"
                    rec_rel = Path(started["path"]).relative_to(cfg.storage.recordings_dir).as_posix()

                    await ws.send(OPUS_20MS_SILENCE)

                    async with http.post(f"{base}/panel/sessions/dev1/pause") as r:
                        assert r.status == 200
                    ctrl1 = json.loads(await ws.recv())
                    assert ctrl1 == {"type": "control", "action": "pause"}

                    async with http.post(f"{base}/panel/sessions/dev1/resume") as r:
                        assert r.status == 200
                    ctrl2 = json.loads(await ws.recv())
                    assert ctrl2 == {"type": "control", "action": "resume"}

                    async with http.post(f"{base}/panel/sessions/dev1/force-stop") as r:
                        assert r.status == 200
                    ctrl3 = json.loads(await ws.recv())
                    assert ctrl3 == {"type": "control", "action": "force_stop"}

                # Listen to recorded file via panel endpoint
                async with http.get(f"{base}/panel/recordings/{rec_rel}") as r:
                    assert r.status == 200
                    assert r.headers["Content-Type"] == "audio/ogg"
                    data = await r.read()
                    assert data.startswith(b"OggS")

                # Describe and delete recording
                async with http.post(
                    f"{base}/panel/recordings/describe",
                    data={"rel_path": rec_rel, "description": "Test memo"},
                ) as r:
                    assert r.status == 200
                    assert "Test memo" in await r.text()

                async with http.post(
                    f"{base}/panel/recordings/delete",
                    data={"rel_path": rec_rel},
                ) as r:
                    assert r.status == 200
                    assert not (cfg.storage.recordings_dir / rec_rel).exists()

                # Admin password change (wrong old password rejected, valid old password succeeds)
                async with http.post(
                    f"{base}/panel/password",
                    data={
                        "old_password": "wrong",
                        "new_password": "new-strong-password",
                        "confirm_password": "new-strong-password",
                    },
                ) as r:
                    assert "Current password is incorrect" in await r.text()

                async with http.post(
                    f"{base}/panel/password",
                    data={
                        "old_password": "pw",
                        "new_password": "new-strong-password",
                        "confirm_password": "new-strong-password",
                    },
                ) as r:
                    assert "Admin password updated" in await r.text()

                await http.post(f"{base}/logout")
                async with http.post(
                    f"{base}/login",
                    data={"username": "admin", "password": "new-strong-password"},
                ) as r:
                    assert r.status == 200
                    assert "Enrolled Devices" in await r.text()
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_session_cookie_persists_across_server_restart(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path / "rec",
            db_path=tmp_path / "test.db",
        ),
        panel=PanelConfig(
            enabled=True,
            admin_username="admin",
            admin_password="pw",
            session_secret="",
        ),
    )

    async def _run() -> None:
        jar = CookieJar(unsafe=True)
        server1 = BlackboxServer(cfg)
        port1 = await server1.start()
        async with ClientSession(cookie_jar=jar) as http:
            async with http.post(
                f"http://127.0.0.1:{port1}/login",
                data={"username": "admin", "password": "pw"},
            ) as r:
                assert r.status == 200
        await server1.stop()

        server2 = BlackboxServer(cfg)
        port2 = await server2.start()
        try:
            async with ClientSession(cookie_jar=jar) as http:
                async with http.get(f"http://127.0.0.1:{port2}/", allow_redirects=False) as r:
                    assert r.status == 200
        finally:
            await server2.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_device_api_recordings_isolation(tmp_path: Path) -> None:
    from blackboxmic.config import AuthConfig

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev-a": "tok-a", "dev-b": "tok-b"}),
        panel=cfg.panel,
    )
    file_a = cfg.storage.recordings_dir / "dev-a" / "2026" / "12" / "11" / "12-00.opus"
    file_b = cfg.storage.recordings_dir / "dev-b" / "2026" / "12" / "11" / "12-01.opus"
    file_a.parent.mkdir(parents=True, exist_ok=True)
    file_b.parent.mkdir(parents=True, exist_ok=True)
    file_a.write_bytes(b"OggS-A")
    file_b.write_bytes(b"OggS-B")

    headers_a = {"X-Device-Id": "dev-a", "Authorization": "Bearer tok-a"}

    async def _run() -> None:
        server = BlackboxServer(cfg)
        port = await server.start()
        base = f"http://127.0.0.1:{port}"
        try:
            async with ClientSession() as http:
                # Web portal /device is removed
                async with http.get(f"{base}/device") as r:
                    assert r.status == 404

                async with http.get(f"{base}/api/device/recordings", headers=headers_a) as r:
                    assert r.status == 200
                    data = await r.json()
                    paths = [item["rel_path"] for item in data["recordings"]]
                    assert paths == ["dev-a/2026/12/11/12-00.opus"]

                async with http.get(
                    f"{base}/api/device/recordings/dev-a/2026/12/11/12-00.opus",
                    headers=headers_a,
                ) as r:
                    assert r.status == 200
                    assert await r.read() == b"OggS-A"

                async with http.get(
                    f"{base}/api/device/recordings/dev-b/2026/12/11/12-01.opus",
                    headers=headers_a,
                ) as r:
                    assert r.status == 404

                async with http.post(
                    f"{base}/api/device/recordings/describe",
                    json={
                        "device_id": "dev-a",
                        "api_key": "tok-a",
                        "rel_path": "dev-a/2026/12/11/12-00.opus",
                        "description": "From phone",
                    },
                ) as r:
                    assert r.status == 200

                async with http.post(
                    f"{base}/api/device/recordings/delete",
                    json={
                        "device_id": "dev-a",
                        "api_key": "tok-a",
                        "rel_path": "dev-a/2026/12/11/12-00.opus",
                    },
                ) as r:
                    assert r.status == 200
                    assert not file_a.exists()
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_session_cookie_persists_across_server_restart(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path / "rec",
            db_path=tmp_path / "test.db",
        ),
        panel=PanelConfig(
            enabled=True,
            admin_username="admin",
            admin_password="pw",
            session_secret="",
        ),
    )

    async def _run() -> None:
        jar = CookieJar(unsafe=True)
        server1 = BlackboxServer(cfg)
        port1 = await server1.start()
        async with ClientSession(cookie_jar=jar) as http:
            async with http.post(
                f"http://127.0.0.1:{port1}/login",
                data={"username": "admin", "password": "pw"},
            ) as r:
                assert r.status == 200
        await server1.stop()

        server2 = BlackboxServer(cfg)
        port2 = await server2.start()
        try:
            async with ClientSession(cookie_jar=jar) as http:
                async with http.get(f"http://127.0.0.1:{port2}/", allow_redirects=False) as r:
                    assert r.status == 200
        finally:
            await server2.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_transcription_worker_and_fts_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, model_size="tiny"),
    )

    rec_rel = "dev1/2026/12/11/13-00.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(
            server.transcriber,
            "_transcribe_sync",
            lambda _path, lang: (lang or "fr", "Bonjour ceci est un test BlackboxMic"),
        )
        port = await server.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # Existing recording should be auto-queued on startup
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)

            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.language == "fr"
            assert "BlackboxMic" in tr.text

            # Failed re-transcription must preserve existing text and language
            server.db.set_transcript(rec_rel, status="error", error="boom")
            tr_after_err = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr_after_err is not None
            assert tr_after_err.status == "error"
            assert tr_after_err.language == "fr"
            assert "BlackboxMic" in tr_after_err.text
            # Restore done for subsequent FTS check
            server.db.set_transcript(rec_rel, status="done", language="fr", text=tr.text)

            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as http:
                await http.post(f"{base}/login", data={"username": "admin", "password": "pw"})
                async with http.get(f"{base}/?q=Bonjour") as r:
                    assert r.status == 200
                    html_text = await r.text()
                    assert rec_rel in html_text
                    assert COMPAT_KEY in html_text
                    assert "Transcription Worker" in html_text
                async with http.get(f"{base}/panel/recording/{rec_rel}") as r:
                    assert r.status == 200
                    detail_html = await r.text()
                    assert "Recording Details" in detail_html
                    assert "Bonjour ceci est un test BlackboxMic" in detail_html
                async with http.get(f"{base}/panel/state") as r:
                    assert r.status == 200
                    st = await r.json()
                    assert st["transcriber"]["completed_count"] == 1
                async with http.get(f"{base}/panel/transcriber/logs") as r:
                    assert r.status == 200
                    logs_html = await r.text()
                    assert "Transcription Worker Logs" in logs_html
                    assert rec_rel in logs_html

                async with http.get(f"{base}/panel/admin") as r:
                    assert r.status == 200
                    admin_html = await r.text()
                    assert "console.groq.com/keys" in admin_html
                    assert "Admin Password" in admin_html

                async with http.post(
                    f"{base}/panel/transcription",
                    data={"provider": "groq", "groq_api_key": "gsk_test_123"},
                ) as r:
                    assert r.status == 200
                    assert "groq" in await r.text()
                    assert server.transcriber.get_provider() == "groq"
                    assert server.transcriber.get_groq_api_key() == "gsk_test_123"

                async with http.post(
                    f"{base}/panel/transcription",
                    data={
                        "provider": "gemini",
                        "gemini_api_key": "AIza_test_456",
                        "gemini_model": "gemini-transcribe-1",
                    },
                ) as r:
                    assert r.status == 200
                    assert "gemini" in await r.text()
                    assert server.transcriber.get_provider() == "gemini"
                    assert server.transcriber.get_gemini_api_key() == "AIza_test_456"
                    assert server.transcriber.get_gemini_model() == "gemini-transcribe-1"
                async with http.get(f"{base}/?q=nonexistentwordxyz") as r:
                    assert r.status == 200
                    assert f"/panel/recordings/{rec_rel}" not in await r.text()
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_session_cookie_persists_across_server_restart(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=0),
        storage=StorageConfig(
            recordings_dir=tmp_path / "rec",
            db_path=tmp_path / "test.db",
        ),
        panel=PanelConfig(
            enabled=True,
            admin_username="admin",
            admin_password="pw",
            session_secret="",
        ),
    )

    async def _run() -> None:
        jar = CookieJar(unsafe=True)
        server1 = BlackboxServer(cfg)
        port1 = await server1.start()
        async with ClientSession(cookie_jar=jar) as http:
            async with http.post(
                f"http://127.0.0.1:{port1}/login",
                data={"username": "admin", "password": "pw"},
            ) as r:
                assert r.status == 200
        await server1.stop()

        server2 = BlackboxServer(cfg)
        port2 = await server2.start()
        try:
            async with ClientSession(cookie_jar=jar) as http:
                async with http.get(f"http://127.0.0.1:{port2}/", allow_redirects=False) as r:
                    assert r.status == 200
        finally:
            await server2.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())


def test_groq_rate_limit_retries_automatically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(enabled=True, provider="groq", groq_api_key="gsk_test"),
    )

    rec_rel = "dev1/2026/12/15/10-25.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    attempts = 0

    async def _fake_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=0)
        return "fr", "Retry succeeded"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fake_groq)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=5.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Retry succeeded"
            assert attempts == 2
        finally:
            await server.stop()

    asyncio.run(_run())


def test_cloud_failover_groq_to_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blackboxmic.config import AuthConfig, TranscriptionConfig
    from blackboxmic.transcriber import GroqRateLimitError

    cfg = _make_panel_config(tmp_path)
    cfg = AppConfig(
        server=cfg.server,
        storage=cfg.storage,
        auth=AuthConfig(devices={"dev1": "tok1"}),
        panel=cfg.panel,
        transcription=TranscriptionConfig(
            enabled=True,
            provider="groq",
            groq_api_key="gsk_test",
            gemini_api_key="AIza_test",
        ),
    )

    rec_rel = "dev1/2026/12/15/10-33.opus"
    rec_file = cfg.storage.recordings_dir / rec_rel
    rec_file.parent.mkdir(parents=True, exist_ok=True)
    rec_file.write_bytes(b"OggS-dummy")

    async def _fail_groq(_path: Path, _lang: str | None) -> tuple[str, str]:
        raise GroqRateLimitError("ASPH limit 1800", retry_after_seconds=600)

    async def _ok_gemini(_path: Path, _lang: str | None) -> tuple[str, str]:
        return "fr", "Transcribed by Gemini failover"

    async def _run() -> None:
        server = BlackboxServer(cfg)
        monkeypatch.setattr(server.transcriber, "_transcribe_groq", _fail_groq)
        monkeypatch.setattr(server.transcriber, "_transcribe_gemini", _ok_gemini)
        await server.start()
        try:
            await asyncio.wait_for(server.transcriber._queue.join(), timeout=2.0)
            tr = server.db.get_transcripts([rec_rel]).get(rec_rel)
            assert tr is not None
            assert tr.status == "done"
            assert tr.text == "Transcribed by Gemini failover"
        finally:
            await server.stop()

    asyncio.run(_run())
