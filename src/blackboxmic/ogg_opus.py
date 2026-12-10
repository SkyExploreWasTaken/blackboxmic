"""Pure-Python Ogg/Opus stream writer with incremental page flushing."""

from __future__ import annotations

import os
import secrets
import struct
from typing import BinaryIO

_OGG_CRC_POLY = 0x04C11DB7


def _build_crc_table() -> list[int]:
    table: list[int] = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            if r & 0x80000000:
                r = ((r << 1) ^ _OGG_CRC_POLY) & 0xFFFFFFFF
            else:
                r = (r << 1) & 0xFFFFFFFF
        table.append(r)
    return table


_OGG_CRC_TABLE = _build_crc_table()


def ogg_crc32(data: bytes) -> int:
    """Compute Ogg CRC-32 (non-reflected MSB-first, poly 0x04C11DB7)."""
    crc = 0
    for byte in data:
        crc = ((crc << 8) ^ _OGG_CRC_TABLE[((crc >> 24) ^ byte) & 0xFF]) & 0xFFFFFFFF
    return crc


# RFC 6716 Section 3.1: frame duration in 48 kHz samples indexed by TOC config (0..31).
_CONFIG_FRAME_SAMPLES_48K = (
    # SILK-only NB (0..3): 10, 20, 40, 60 ms
    480, 960, 1920, 2880,
    # SILK-only MB (4..7): 10, 20, 40, 60 ms
    480, 960, 1920, 2880,
    # SILK-only WB (8..11): 10, 20, 40, 60 ms
    480, 960, 1920, 2880,
    # Hybrid SWB (12..13): 10, 20 ms
    480, 960,
    # Hybrid FB (14..15): 10, 20 ms
    480, 960,
    # CELT-only NB (16..19): 2.5, 5, 10, 20 ms
    120, 240, 480, 960,
    # CELT-only WB (20..23): 2.5, 5, 10, 20 ms
    120, 240, 480, 960,
    # CELT-only SWB (24..27): 2.5, 5, 10, 20 ms
    120, 240, 480, 960,
    # CELT-only FB (28..31): 2.5, 5, 10, 20 ms
    120, 240, 480, 960,
)


def opus_packet_samples_48k(packet: bytes) -> int:
    """Return the number of 48 kHz samples encoded in an Opus packet (RFC 6716)."""
    if not packet:
        raise ValueError("Empty Opus packet")
    toc = packet[0]
    config = (toc >> 3) & 0x1F
    code = toc & 0x03
    frame_samples = _CONFIG_FRAME_SAMPLES_48K[config]

    if code == 0:
        frame_count = 1
    elif code in (1, 2):
        frame_count = 2
    else:
        if len(packet) < 2:
            raise ValueError("Truncated Opus code-3 packet")
        frame_count = packet[1] & 0x3F
        if frame_count == 0:
            raise ValueError("Invalid Opus frame count 0")

    return frame_samples * frame_count


def _lace_packet(size: int) -> list[int]:
    """Encode a single packet length into Ogg segment lacing values."""
    segments: list[int] = []
    remaining = size
    while remaining >= 255:
        segments.append(255)
        remaining -= 255
    segments.append(remaining)
    return segments


class OggOpusWriter:
    """Writes Opus packets into a valid, incrementally flushed Ogg/Opus stream."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        channels: int = 1,
        input_sample_rate: int = 48000,
        pre_skip: int = 312,
        vendor: str = "BlackboxMic",
        serial: int | None = None,
    ) -> None:
        if channels not in (1, 2):
            raise ValueError(f"Unsupported channel count: {channels}")
        self._stream = stream
        self._channels = channels
        self._input_sample_rate = input_sample_rate
        self._pre_skip = pre_skip
        self._serial = serial if serial is not None else secrets.randbits(32)
        self._page_seq = 0
        self._granule_pos = 0
        self._pending_packets: list[bytes] = []
        self._pending_segments: list[int] = []
        self._closed = False

        self._write_headers(vendor)

    def _write_headers(self, vendor: str) -> None:
        opus_head = struct.pack(
            "<8sBBHIhB",
            b"OpusHead",
            1,
            self._channels,
            self._pre_skip,
            self._input_sample_rate,
            0,
            0,
        )
        self._write_page([opus_head], granule_pos=0, header_type=0x02)

        vendor_bytes = vendor.encode("utf-8")
        opus_tags = (
            b"OpusTags"
            + struct.pack("<I", len(vendor_bytes))
            + vendor_bytes
            + struct.pack("<I", 0)
        )
        self._write_page([opus_tags], granule_pos=0, header_type=0x00)
        self.flush()

    def _write_page(
        self,
        packets: list[bytes],
        *,
        granule_pos: int,
        header_type: int,
    ) -> None:
        segments: list[int] = []
        for pkt in packets:
            segments.extend(_lace_packet(len(pkt)))

        if len(segments) > 255:
            raise ValueError("Ogg page segment count exceeds 255")

        header_wo_crc = struct.pack(
            "<4sBBQIIIB",
            b"OggS",
            0,
            header_type,
            granule_pos,
            self._serial,
            self._page_seq,
            0,
            len(segments),
        )
        seg_table = bytes(segments)
        payload = b"".join(packets)
        crc = ogg_crc32(header_wo_crc + seg_table + payload)

        header = struct.pack(
            "<4sBBQIIIB",
            b"OggS",
            0,
            header_type,
            granule_pos,
            self._serial,
            self._page_seq,
            crc,
            len(segments),
        )
        self._stream.write(header + seg_table + payload)
        self._page_seq += 1

    def write_packet(self, packet: bytes, samples_48k: int | None = None) -> None:
        """Buffer an Opus packet and emit an Ogg page if segment limit is reached."""
        if self._closed:
            raise ValueError("Cannot write to closed OggOpusWriter")
        if not packet:
            return

        pkt_samples = (
            samples_48k if samples_48k is not None else opus_packet_samples_48k(packet)
        )
        pkt_segments = _lace_packet(len(packet))

        if len(pkt_segments) > 255:
            raise ValueError(f"Opus packet too large for single Ogg page: {len(packet)} bytes")

        if len(self._pending_segments) + len(pkt_segments) > 255:
            self._emit_pending_page(header_type=0x00)

        self._pending_packets.append(packet)
        self._pending_segments.extend(pkt_segments)
        self._granule_pos += pkt_samples

    def _emit_pending_page(self, *, header_type: int) -> None:
        if not self._pending_packets and header_type == 0x00:
            return
        self._write_page(
            self._pending_packets,
            granule_pos=self._granule_pos,
            header_type=header_type,
        )
        self._pending_packets.clear()
        self._pending_segments.clear()

    def flush(self, *, sync: bool = False) -> None:
        """Emit any buffered audio packets as a complete Ogg page and flush OS buffers."""
        if self._closed:
            return
        if self._pending_packets:
            self._emit_pending_page(header_type=0x00)
        self._stream.flush()
        if sync:
            try:
                os.fsync(self._stream.fileno())
            except OSError:
                pass

    def close(self) -> None:
        """Emit final EOS Ogg page, flush to disk, and close the underlying stream."""
        if self._closed:
            return
        self._emit_pending_page(header_type=0x04)
        self._stream.flush()
        try:
            os.fsync(self._stream.fileno())
        except OSError:
            pass
        self._stream.close()
        self._closed = True
