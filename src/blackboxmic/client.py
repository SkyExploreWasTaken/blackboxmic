"""Test streaming client for BlackboxMic (tone, file, or Linux microphone)."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import logging
import struct
import subprocess
import sys
from typing import Iterator

from websockets.asyncio.client import connect

from blackboxmic import __version__
from blackboxmic.version_compat import COMPAT_KEY

logger = logging.getLogger("blackboxmic.client")


def iter_ogg_packets(stream) -> Iterator[bytes]:
    """Yield raw packet payloads from a binary Ogg stream."""
    packet_buf = bytearray()
    while True:
        header = stream.read(27)
        if len(header) < 27:
            break
        magic, _ver, _hdr_type, _granule, _serial, _seq, _crc, num_segs = struct.unpack(
            "<4sBBQIIIB", header
        )
        if magic != b"OggS":
            raise ValueError(f"Invalid Ogg page magic: {magic!r}")
        seg_table = stream.read(num_segs)
        if len(seg_table) < num_segs:
            break
        payload = stream.read(sum(seg_table))
        if len(payload) < sum(seg_table):
            break

        offset = 0
        for seg_len in seg_table:
            packet_buf.extend(payload[offset : offset + seg_len])
            offset += seg_len
            if seg_len < 255:
                yield bytes(packet_buf)
                packet_buf.clear()


def _build_ffmpeg_cmd(mode: str, input_path: str | None, bitrate_kbps: int) -> list[str]:
    if mode == "tone":
        src = ["-f", "lavfi", "-re", "-i", "sine=frequency=440:sample_rate=48000"]
    elif mode == "file":
        if not input_path:
            raise ValueError("--input is required when --mode=file")
        src = ["-re", "-i", input_path]
    elif mode == "mic":
        src = ["-f", "pulse", "-i", "default"]
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        *src,
        "-ac",
        "1",
        "-ar",
        "48000",
        "-c:a",
        "libopus",
        "-b:a",
        f"{bitrate_kbps}k",
        "-frame_duration",
        "20",
        "-f",
        "ogg",
        "pipe:1",
    ]


async def stream_audio(
    url: str,
    device_id: str,
    token: str,
    mode: str,
    input_path: str | None = None,
    bitrate_kbps: int = 24,
    duration_seconds: float | None = None,
    abrupt: bool = False,
) -> str:
    """Connect to BlackboxMic server and stream Opus packets from ffmpeg."""
    cmd = _build_ffmpeg_cmd(mode, input_path, bitrate_kbps)
    if duration_seconds is not None and duration_seconds > 0:
        # Insert -t before output pipe:1
        cmd = [*cmd[:-1], "-t", str(duration_seconds), cmd[-1]]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    assert proc.stdout is not None

    recorded_path = ""
    try:
        async with connect(url) as ws:
            await ws.send(
                json.dumps(
                    {
                        "type": "start",
                        "device_id": device_id,
                        "token": token,
                        "compat_key": COMPAT_KEY,
                        "client_version": __version__,
                        "channels": 1,
                        "sample_rate": 48000,
                        "started_at": datetime.now().astimezone().isoformat(),
                    }
                )
            )
            started = json.loads(await ws.recv())
            if started.get("type") != "started":
                raise RuntimeError(f"Unexpected server response: {started}")
            recorded_path = str(started["path"])
            logger.info("Streaming (%s) -> %s", mode, recorded_path)

            loop = asyncio.get_running_loop()
            packets_sent = 0
            pkt_iter = iter_ogg_packets(proc.stdout)

            def _next_packet() -> bytes | None:
                for pkt in pkt_iter:
                    if pkt.startswith(b"OpusHead") or pkt.startswith(b"OpusTags"):
                        continue
                    return pkt
                return None

            while True:
                pkt = await loop.run_in_executor(None, _next_packet)
                if pkt is None:
                    break
                await ws.send(pkt)
                packets_sent += 1
                if packets_sent % 50 == 0:
                    logger.info("Sent %d Opus packets (~%.1fs)", packets_sent, packets_sent * 0.02)

            if not abrupt:
                await ws.send(json.dumps({"type": "stop"}))
                await ws.recv()
            logger.info("Finished (%d packets)", packets_sent)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)

    return recorded_path


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for blackboxmic-client."""
    parser = argparse.ArgumentParser(description="BlackboxMic test streaming client")
    parser.add_argument("--url", default="ws://127.0.0.1:8765", help="Server WebSocket URL")
    parser.add_argument("--device-id", default="galaxy-s22", help="Device identifier")
    parser.add_argument("--token", default="dev-token-local-only", help="Device auth token")
    parser.add_argument(
        "--mode",
        choices=["tone", "mic", "file"],
        default="tone",
        help="Audio source mode (default: tone)",
    )
    parser.add_argument("--input", help="Input audio file path (when --mode=file)")
    parser.add_argument("--bitrate-kbps", type=int, default=24, help="Opus bitrate in kbps")
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Optional duration in seconds (default: stream until Ctrl+C / EOF)",
    )
    parser.add_argument(
        "--abrupt",
        action="store_true",
        help="Drop WebSocket without sending stop (simulates crash/device loss)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        asyncio.run(
            stream_audio(
                url=args.url,
                device_id=args.device_id,
                token=args.token,
                mode=args.mode,
                input_path=args.input,
                bitrate_kbps=args.bitrate_kbps,
                duration_seconds=args.duration,
                abrupt=args.abrupt,
            )
        )
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
