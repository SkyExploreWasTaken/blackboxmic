"""Unified async WebSocket + HTTP web panel server for BlackboxMic."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
import hmac
import json
import logging
from pathlib import Path
import secrets
import signal
import time
from typing import Any

from aiohttp import WSMsgType, web

from blackboxmic import __version__
from blackboxmic.config import AppConfig, load_config
from blackboxmic.crypto_io import EncryptedFileStream, parse_master_key
from blackboxmic.db import Database, DeviceRecord, verify_ecdsa_signature
from blackboxmic.ogg_opus import OggOpusWriter
from blackboxmic.storage import open_recording_file, sanitize_device_id
from blackboxmic.transcriber import TranscriptionWorker
from blackboxmic.version_compat import COMPAT_KEY
from blackboxmic.web_panel import WebPanel

logger = logging.getLogger("blackboxmic.server")


@dataclass
class ActiveSession:
    """Tracks an active WebSocket recording session for live panel control."""

    device_id: str
    ws: web.WebSocketResponse
    writer: OggOpusWriter
    recording_path: Path
    started_at: str
    paused: bool = False


def _extract_bearer_token(request: web.Request) -> str | None:
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None
    prefix = "Bearer "
    if auth_header.startswith(prefix):
        return auth_header[len(prefix) :].strip()
    return None


def _verify_static_device(config: AppConfig, device_id: str, token: str | None) -> bool:
    expected = config.auth.devices.get(device_id)
    if not expected or not token:
        return False
    return hmac.compare_digest(expected, token)


def _parse_started_at(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, str) and raw_ts.strip():
        dt = datetime.fromisoformat(raw_ts.strip())
        if dt.tzinfo is None:
            return dt.astimezone()
        return dt
    return datetime.now().astimezone()


def _recommend_bitrate(rtt_ms: float | None, dropped_frames: int) -> int:
    """Suggest an Opus bitrate (bps) based on client-reported network stats."""
    if dropped_frames > 0 or (rtt_ms is not None and rtt_ms > 500):
        return 12000
    if rtt_ms is not None and rtt_ms > 200:
        return 16000
    return 24000


class BlackboxServer:
    """Manages WebSocket audio ingestion sessions, pairing API, and admin panel."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._master_key = parse_master_key(config.storage.encryption_key)
        self.db = Database(config.storage.db_path)
        self.active_sessions: dict[str, ActiveSession] = {}
        self.transcriber = TranscriptionWorker(
            config.transcription,
            config.storage.recordings_dir,
            self.db,
            master_key=self._master_key,
        )
        self.panel = WebPanel(config, self.db, self)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._active_writers: set[OggOpusWriter] = set()

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._handle_root)
        app.router.add_get("/ws", self._handle_websocket)
        self.panel.register_routes(app)
        return app

    async def control_session(self, device_id: str, action: str) -> bool:
        """Send pause, resume, or force_stop to a live recording session."""
        session = self.active_sessions.get(device_id)
        if session is None or session.ws.closed:
            return False
        if action == "pause":
            session.paused = True
            await session.ws.send_str(json.dumps({"type": "control", "action": "pause"}))
            return True
        if action == "resume":
            session.paused = False
            await session.ws.send_str(json.dumps({"type": "control", "action": "resume"}))
            return True
        if action == "force_stop":
            with suppress(Exception):
                await session.ws.send_str(
                    json.dumps({"type": "control", "action": "force_stop"})
                )
                await session.ws.close(code=1000, message=b"Force stopped by admin")
            return True
        return False

    async def start(self) -> int:
        """Start listening for HTTP/WebSocket connections and return the bound port."""
        app = self.build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner,
            self.config.server.host,
            self.config.server.port,
        )
        await self._site.start()
        self.transcriber.start()
        sockets = self._site._server.sockets if self._site._server else []
        bound_port = sockets[0].getsockname()[1] if sockets else self.config.server.port
        logger.info(
            "BlackboxMic listening on %s:%d (recordings -> %s)",
            self.config.server.host,
            bound_port,
            self.config.storage.recordings_dir,
        )
        return bound_port

    async def stop(self) -> None:
        """Close the server, flush all active recordings, and close the DB."""
        await self.transcriber.stop()
        for writer in list(self._active_writers):
            writer.close()
        self._active_writers.clear()
        self.active_sessions.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        self.db.close()

    def _open_writer(
        self,
        device_id: str,
        started_at: datetime,
        channels: int,
        sample_rate: int,
    ) -> tuple[Path, OggOpusWriter]:
        recording_path, file_obj = open_recording_file(
            self.config.storage.recordings_dir,
            device_id,
            started_at,
            time_separator=self.config.storage.time_separator,
        )
        stream = (
            EncryptedFileStream(file_obj, self._master_key)
            if self._master_key is not None
            else file_obj
        )
        writer = OggOpusWriter(
            stream,
            channels=channels,
            input_sample_rate=sample_rate,
        )
        return recording_path, writer

    async def _handle_root(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._handle_websocket(request)
        return await self.panel.handle_dashboard(request)

    async def _handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(
            heartbeat=self.config.server.ping_interval_seconds,
            max_msg_size=1024 * 1024,
        )
        await ws.prepare(request)

        peer = request.remote
        writer: OggOpusWriter | None = None
        flush_task: asyncio.Task[None] | None = None
        recording_path: Path | None = None
        session_device_id: str | None = None

        try:
            first_msg = await asyncio.wait_for(ws.receive(), timeout=15.0)
            if first_msg.type != WSMsgType.TEXT:
                await ws.close(code=1008, message=b"Expected JSON start message")
                return ws

            payload = json.loads(first_msg.data)
            if not isinstance(payload, dict) or payload.get("type") != "start":
                await ws.close(code=1008, message=b"First message must have type='start'")
                return ws

            client_compat = str(payload.get("compat_key", "")).strip()
            if client_compat != COMPAT_KEY:
                client_ver = str(payload.get("client_version", "unknown"))
                err_msg = (
                    f"Version mismatch: server requires {COMPAT_KEY}, "
                    f"client ({client_ver}) sent {client_compat or 'none'}."
                )
                logger.warning("Rejected %s: %s", peer, err_msg)
                await ws.send_str(
                    json.dumps(
                        {
                            "type": "error",
                            "code": "version_mismatch",
                            "message": err_msg,
                            "compat_key": COMPAT_KEY,
                        }
                    )
                )
                await ws.close(code=4002, message=b"Version mismatch")
                return ws

            raw_device_id = str(payload.get("device_id", ""))
            try:
                device_id = sanitize_device_id(raw_device_id)
            except ValueError:
                await ws.close(code=1008, message=b"Invalid device_id")
                return ws

            token = _extract_bearer_token(request) or (
                str(payload["token"]) if "token" in payload else None
            )

            db_device: DeviceRecord | None = self.db.verify_device_key(device_id, token or "")
            if db_device is None and not _verify_static_device(self.config, device_id, token):
                logger.warning("Rejected unauthorized connection for device=%s from %s", device_id, peer)
                await ws.close(code=4001, message=b"Unauthorized")
                return ws

            if db_device is not None:
                nonce = secrets.token_hex(32)
                await ws.send_str(json.dumps({"type": "challenge", "nonce": nonce}))
                chal_msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
                if chal_msg.type != WSMsgType.TEXT:
                    await ws.close(code=4001, message=b"Expected challenge_response")
                    return ws
                chal_payload = json.loads(chal_msg.data)
                if (
                    not isinstance(chal_payload, dict)
                    or chal_payload.get("type") != "challenge_response"
                    or not verify_ecdsa_signature(
                        db_device.public_key_b64,
                        nonce,
                        str(chal_payload.get("signature", "")),
                    )
                ):
                    logger.warning("Failed hardware signature for device=%s from %s", device_id, peer)
                    await ws.close(code=4001, message=b"Invalid hardware signature")
                    return ws
                self.db.touch_device_seen(device_id)

            channels = int(payload.get("channels", 1))
            sample_rate = int(payload.get("sample_rate", 48000))
            language_hint = str(payload.get("language", "auto")).strip().lower() or "auto"
            started_at = _parse_started_at(payload.get("started_at"))

            recording_path, writer = self._open_writer(
                device_id, started_at, channels, sample_rate
            )
            self._active_writers.add(writer)
            session_device_id = device_id
            session = ActiveSession(
                device_id=device_id,
                ws=ws,
                writer=writer,
                recording_path=recording_path,
                started_at=started_at.isoformat(),
            )
            self.active_sessions[device_id] = session

            logger.info("Started recording device=%s -> %s", device_id, recording_path)
            await ws.send_str(
                json.dumps(
                    {
                        "type": "started",
                        "path": str(recording_path),
                        "flush_interval_seconds": self.config.storage.flush_interval_seconds,
                        "compat_key": COMPAT_KEY,
                        "server_version": __version__,
                    }
                )
            )

            flush_interval = self.config.storage.flush_interval_seconds
            max_segment_seconds = self.config.storage.max_segment_seconds
            last_flush = time.monotonic()
            segment_started_at = last_flush

            async def _periodic_flush() -> None:
                nonlocal last_flush
                while True:
                    await asyncio.sleep(flush_interval)
                    if writer is not None:
                        writer.flush(sync=True)
                        last_flush = time.monotonic()

            flush_task = asyncio.create_task(_periodic_flush())

            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    if not session.paused:
                        now = time.monotonic()
                        if (
                            max_segment_seconds > 0
                            and now - segment_started_at >= max_segment_seconds
                        ):
                            finished_path = recording_path
                            writer.close()
                            self._active_writers.discard(writer)
                            if finished_path is not None:
                                rel = finished_path.relative_to(
                                    self.config.storage.recordings_dir
                                ).as_posix()
                                self.transcriber.enqueue(rel, language_hint)
                            recording_path, writer = self._open_writer(
                                device_id,
                                datetime.now().astimezone(),
                                channels,
                                sample_rate,
                            )
                            self._active_writers.add(writer)
                            session.writer = writer
                            session.recording_path = recording_path
                            segment_started_at = now
                            last_flush = now
                            logger.info("Rotated recording device=%s -> %s", device_id, recording_path)

                        writer.write_packet(msg.data)
                        if now - last_flush >= flush_interval:
                            writer.flush(sync=True)
                            last_flush = now
                elif msg.type == WSMsgType.TEXT:
                    ctrl = json.loads(msg.data)
                    if not isinstance(ctrl, dict):
                        continue
                    msg_type = ctrl.get("type")
                    if msg_type == "ping":
                        await ws.send_str(json.dumps({"type": "pong"}))
                    elif msg_type == "quality":
                        bitrate = _recommend_bitrate(
                            ctrl.get("rtt_ms"),
                            int(ctrl.get("dropped_frames", 0)),
                        )
                        await ws.send_str(
                            json.dumps({"type": "bitrate_hint", "bitrate_bps": bitrate})
                        )
                    elif msg_type == "stop":
                        await ws.send_str(json.dumps({"type": "stopped"}))
                        await ws.close()
                        break
                elif msg.type == WSMsgType.ERROR:
                    break

        except TimeoutError:
            logger.warning("Handshake timeout from %s", peer)
            with suppress(Exception):
                await ws.close(code=1008, message=b"Handshake timeout")
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("Protocol error from %s: %s", peer, exc)
            with suppress(Exception):
                await ws.close(code=1008, message=b"Invalid message")
        finally:
            if flush_task is not None:
                flush_task.cancel()
                with suppress(asyncio.CancelledError):
                    await flush_task
            if session_device_id is not None:
                cur = self.active_sessions.get(session_device_id)
                if cur is not None and cur.ws is ws:
                    self.active_sessions.pop(session_device_id, None)
            if writer is not None:
                writer.close()
                self._active_writers.discard(writer)
                logger.info("Finalized recording %s", recording_path)
                if recording_path is not None and recording_path.is_file():
                    with suppress(ValueError):
                        rel = recording_path.relative_to(
                            self.config.storage.recordings_dir
                        ).as_posix()
                        self.transcriber.enqueue(rel, language_hint)

        return ws


async def _run_server(config: AppConfig) -> None:
    server = BlackboxServer(config)
    await server.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()
    logger.info("Shutting down BlackboxMic server...")
    await server.stop()


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for blackboxmic-server."""
    parser = argparse.ArgumentParser(description="BlackboxMic audio streaming server")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.toml"),
        help="Path to TOML configuration file (default: config.toml)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args.config)
    asyncio.run(_run_server(config))


if __name__ == "__main__":
    main()
