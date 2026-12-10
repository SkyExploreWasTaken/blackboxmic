"""Async WebSocket server for receiving live Opus audio streams."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
from datetime import datetime
import hmac
import json
import logging
from pathlib import Path
import signal
import time
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from blackboxmic.config import AppConfig, load_config
from blackboxmic.ogg_opus import OggOpusWriter
from blackboxmic.storage import open_recording_file, sanitize_device_id

logger = logging.getLogger("blackboxmic.server")


def _extract_bearer_token(conn: ServerConnection) -> str | None:
    auth_header = conn.request.headers.get("Authorization") if conn.request else None
    if not auth_header:
        return None
    prefix = "Bearer "
    if auth_header.startswith(prefix):
        return auth_header[len(prefix) :].strip()
    return None


def _verify_device(config: AppConfig, device_id: str, token: str | None) -> bool:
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
    """Manages WebSocket audio ingestion sessions and graceful shutdown."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._server: Server | None = None
        self._active_writers: set[OggOpusWriter] = set()

    async def start(self) -> int:
        """Start listening for WebSocket connections and return the bound port."""
        self._server = await serve(
            self._handle_connection,
            self.config.server.host,
            self.config.server.port,
            ping_interval=self.config.server.ping_interval_seconds,
            ping_timeout=self.config.server.ping_timeout_seconds,
            max_size=1024 * 1024,
        )
        sockets = self._server.sockets
        bound_port = sockets[0].getsockname()[1] if sockets else self.config.server.port
        logger.info(
            "BlackboxMic listening on %s:%d (recordings -> %s)",
            self.config.server.host,
            bound_port,
            self.config.storage.recordings_dir,
        )
        return bound_port

    async def stop(self) -> None:
        """Close the WebSocket server and flush all active recordings."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for writer in list(self._active_writers):
            writer.close()
        self._active_writers.clear()

    async def serve_forever(self) -> None:
        """Run until cancelled."""
        if self._server is None:
            await self.start()
        assert self._server is not None
        await self._server.serve_forever()

    async def _handle_connection(self, conn: ServerConnection) -> None:
        peer = conn.remote_address
        writer: OggOpusWriter | None = None
        flush_task: asyncio.Task[None] | None = None
        recording_path: Path | None = None

        try:
            first_msg = await asyncio.wait_for(conn.recv(), timeout=15.0)
            if not isinstance(first_msg, str):
                await conn.close(code=1008, reason="Expected JSON start message")
                return

            payload = json.loads(first_msg)
            if not isinstance(payload, dict) or payload.get("type") != "start":
                await conn.close(code=1008, reason="First message must have type='start'")
                return

            raw_device_id = str(payload.get("device_id", ""))
            try:
                device_id = sanitize_device_id(raw_device_id)
            except ValueError:
                await conn.close(code=1008, reason="Invalid device_id")
                return

            token = _extract_bearer_token(conn) or (
                str(payload["token"]) if "token" in payload else None
            )
            if not _verify_device(self.config, device_id, token):
                logger.warning("Rejected unauthorized connection for device=%s from %s", device_id, peer)
                await conn.close(code=4001, reason="Unauthorized")
                return

            channels = int(payload.get("channels", 1))
            sample_rate = int(payload.get("sample_rate", 48000))
            started_at = _parse_started_at(payload.get("started_at"))

            recording_path, file_obj = open_recording_file(
                self.config.storage.recordings_dir,
                device_id,
                started_at,
                time_separator=self.config.storage.time_separator,
            )
            writer = OggOpusWriter(
                file_obj,
                channels=channels,
                input_sample_rate=sample_rate,
            )
            self._active_writers.add(writer)

            logger.info("Started recording device=%s -> %s", device_id, recording_path)
            await conn.send(
                json.dumps(
                    {
                        "type": "started",
                        "path": str(recording_path),
                        "flush_interval_seconds": self.config.storage.flush_interval_seconds,
                    }
                )
            )

            flush_interval = self.config.storage.flush_interval_seconds
            last_flush = time.monotonic()

            async def _periodic_flush() -> None:
                nonlocal last_flush
                while True:
                    await asyncio.sleep(flush_interval)
                    if writer is not None:
                        writer.flush(sync=True)
                        last_flush = time.monotonic()

            flush_task = asyncio.create_task(_periodic_flush())

            async for message in conn:
                if isinstance(message, bytes):
                    writer.write_packet(message)
                    now = time.monotonic()
                    if now - last_flush >= flush_interval:
                        writer.flush(sync=True)
                        last_flush = now
                elif isinstance(message, str):
                    ctrl = json.loads(message)
                    if not isinstance(ctrl, dict):
                        continue
                    msg_type = ctrl.get("type")
                    if msg_type == "ping":
                        await conn.send(json.dumps({"type": "pong"}))
                    elif msg_type == "quality":
                        bitrate = _recommend_bitrate(
                            ctrl.get("rtt_ms"),
                            int(ctrl.get("dropped_frames", 0)),
                        )
                        await conn.send(
                            json.dumps({"type": "bitrate_hint", "bitrate_bps": bitrate})
                        )
                    elif msg_type == "stop":
                        await conn.send(json.dumps({"type": "stopped"}))
                        break

        except TimeoutError:
            logger.warning("Handshake timeout from %s", peer)
            with suppress(Exception):
                await conn.close(code=1008, reason="Handshake timeout")
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("Protocol error from %s: %s", peer, exc)
            with suppress(Exception):
                await conn.close(code=1008, reason="Invalid message")
        except ConnectionClosed:
            logger.info("Client disconnected (%s) -> %s", peer, recording_path)
        finally:
            if flush_task is not None:
                flush_task.cancel()
                with suppress(asyncio.CancelledError):
                    await flush_task
            if writer is not None:
                writer.close()
                self._active_writers.discard(writer)
                logger.info("Finalized recording %s", recording_path)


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
