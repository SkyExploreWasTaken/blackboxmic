"""Background Whisper transcription worker for finalized recordings."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import logging
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from aiohttp import ClientSession, FormData
import numpy as np

from blackboxmic.config import TranscriptionConfig
from blackboxmic.crypto_io import decrypt_recording_bytes, is_encrypted_file
from blackboxmic.db import Database

logger = logging.getLogger("blackboxmic.transcriber")

_RETRY_IN_RE = re.compile(r"try again in\s+(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", re.IGNORECASE)


class GroqRateLimitError(RuntimeError):
    """Raised when Groq rejects a request due to ASPH/RPM rate limits."""

    def __init__(self, message: str, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def _parse_retry_after(header_val: str | None, body: str) -> int:
    if header_val:
        try:
            return max(30, int(float(header_val)))
        except ValueError:
            pass
    m = _RETRY_IN_RE.search(body)
    if m:
        mins = int(m.group(1) or 0)
        secs = float(m.group(2) or 0)
        total = int(mins * 60 + secs)
        if total > 0:
            return max(30, total + 5)
    return 600


class _MemoryLogHandler(logging.Handler):
    """Stores recent transcription log lines in a bounded ring buffer."""

    def __init__(self, buf: deque[str]) -> None:
        super().__init__(level=logging.INFO)
        self._buf = buf
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buf.append(self.format(record))
        except Exception:
            pass


class TranscriptionWorker:
    """Runs faster-whisper in a background thread queue without blocking streaming."""

    def __init__(
        self,
        config: TranscriptionConfig,
        recordings_dir: Path,
        db: Database,
        *,
        master_key: bytes | None = None,
    ) -> None:
        self._config = config
        self._recordings_dir = recordings_dir
        self._db = db
        self._master_key = master_key
        self._queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._model: Any = None
        self._state: str = "idle" if config.enabled else "disabled"
        self._current_file: str | None = None
        self._current_language: str | None = None
        self._job_started_at: float | None = None
        self._completed_count: int = 0
        self._failed_count: int = 0
        self._last_summary: str = ""
        self._log_lines: deque[str] = deque(maxlen=500)
        self._log_handler: _MemoryLogHandler | None = None

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    def get_logs(self) -> list[str]:
        return list(self._log_lines)

    def get_provider(self) -> str:
        val = (self._db.get_setting("transcription_provider") or self._config.provider).strip().lower()
        return val if val in {"local", "groq"} else "local"

    def get_groq_api_key(self) -> str:
        val = self._db.get_setting("groq_api_key")
        if val is not None:
            return val.strip()
        return self._config.groq_api_key.strip()

    def get_status(self) -> dict[str, Any]:
        elapsed = (
            round(time.monotonic() - self._job_started_at, 1)
            if self._job_started_at is not None
            else None
        )
        provider = self.get_provider()
        return {
            "enabled": self._config.enabled,
            "provider": provider,
            "groq_configured": bool(self.get_groq_api_key()),
            "state": self._state,
            "model_size": self._config.groq_model if provider == "groq" else self._config.model_size,
            "device": "groq-api" if provider == "groq" else self._config.device,
            "compute_type": "cloud" if provider == "groq" else self._config.compute_type,
            "model_loaded": self._model is not None,
            "current_file": self._current_file,
            "current_language": self._current_language or "auto",
            "elapsed_seconds": elapsed,
            "queue_size": self._queue.qsize(),
            "completed_count": self._completed_count,
            "failed_count": self._failed_count,
            "last_summary": self._last_summary,
        }

    def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
        if self._log_handler is None:
            self._log_handler = _MemoryLogHandler(self._log_lines)
            for name in ("blackboxmic.transcriber", "faster_whisper"):
                lg = logging.getLogger(name)
                if lg.level == logging.NOTSET or lg.level > logging.INFO:
                    lg.setLevel(logging.INFO)
                lg.addHandler(self._log_handler)
        self.enqueue_missing()
        self._task = asyncio.create_task(self._run_loop())

    def enqueue_missing(self) -> int:
        """Scan recordings_dir and queue any existing .opus files not yet transcribed."""
        if not self.enabled or not self._recordings_dir.exists():
            return 0
        done = self._db.get_transcribed_paths()
        files = [p for p in self._recordings_dir.rglob("*.opus") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        count = 0
        for p in files:
            try:
                rel = p.relative_to(self._recordings_dir).as_posix()
            except ValueError:
                continue
            if rel not in done:
                self.enqueue(rel, None)
                count += 1
        if count:
            logger.info("Queued %d untranscribed recording(s) on startup", count)
        return count

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        if self._log_handler is not None:
            for name in ("blackboxmic.transcriber", "faster_whisper"):
                logging.getLogger(name).removeHandler(self._log_handler)
            self._log_handler = None

    def enqueue(self, rel_path: str, language: str | None = None) -> None:
        if not self.enabled:
            return
        lang = None if not language or language == "auto" else language
        self._db.set_transcript(rel_path, status="queued", language=lang or "")
        self._queue.put_nowait((rel_path, lang))

    def _get_model(self) -> Any:
        if self._model is None:
            self._state = "loading_model"
            from faster_whisper import WhisperModel

            logger.info(
                "Loading WhisperModel(%s, device=%s, compute_type=%s)",
                self._config.model_size,
                self._config.device,
                self._config.compute_type,
            )
            self._model = WhisperModel(
                self._config.model_size,
                device=self._config.device,
                compute_type=self._config.compute_type,
            )
        return self._model

    def _decode_audio_16k(self, full_path: Path) -> np.ndarray:
        if is_encrypted_file(full_path):
            if self._master_key is None:
                raise RuntimeError("Encrypted recording requires storage.encryption_key")
            raw_bytes = decrypt_recording_bytes(full_path, self._master_key)
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-f",
                    "f32le",
                    "pipe:1",
                ],
                input=raw_bytes,
                capture_output=True,
                check=True,
            )
            return np.frombuffer(proc.stdout, dtype=np.float32)

        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(full_path),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "f32le",
                "pipe:1",
            ],
            capture_output=True,
            check=True,
        )
        return np.frombuffer(proc.stdout, dtype=np.float32)

    def _transcribe_sync(self, full_path: Path, language: str | None) -> tuple[str, str]:
        audio = self._decode_audio_16k(full_path)
        if audio.size == 0:
            return language or "", ""
        model = self._get_model()
        self._state = "transcribing"
        segments, info = model.transcribe(
            audio,
            language=language,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        detected_lang = getattr(info, "language", "") or (language or "")
        return detected_lang, text

    async def _transcribe_groq(self, full_path: Path, language: str | None) -> tuple[str, str]:
        api_key = self.get_groq_api_key()
        if not api_key:
            raise RuntimeError("Groq provider selected but no Groq API key is configured")

        if is_encrypted_file(full_path):
            if self._master_key is None:
                raise RuntimeError("Encrypted recording requires storage.encryption_key")
            audio_bytes = decrypt_recording_bytes(full_path, self._master_key)
        else:
            audio_bytes = full_path.read_bytes()

        if len(audio_bytes) > 25 * 1024 * 1024:
            raise RuntimeError("Recording exceeds Groq 25 MB upload limit; use local provider")

        form = FormData()
        form.add_field(
            "file",
            audio_bytes,
            filename=full_path.with_suffix(".ogg").name,
            content_type="audio/ogg",
        )
        form.add_field("model", self._config.groq_model)
        form.add_field("response_format", "verbose_json")
        if language:
            form.add_field("language", language)

        logger.info("Transcribing %s via Groq (%s)", full_path.name, self._config.groq_model)
        async with ClientSession() as http:
            async with http.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                data=form,
            ) as resp:
                body = await resp.text()
                if resp.status in (413, 429) and (
                    "ASPH" in body or "rate_limit" in body or resp.status == 429
                ):
                    wait_s = _parse_retry_after(resp.headers.get("Retry-After"), body)
                    raise GroqRateLimitError(
                        f"Groq rate limit HTTP {resp.status}: {body[:200]}",
                        retry_after_seconds=wait_s,
                    )
                if resp.status != 200:
                    raise RuntimeError(f"Groq API HTTP {resp.status}: {body[:200]}")
                data = await resp.json()

        text = str(data.get("text", "")).strip()
        detected_lang = str(data.get("language", "") or (language or "")).strip()
        return detected_lang, text

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            rel_path, language = await self._queue.get()
            provider = self.get_provider()
            self._current_file = rel_path
            self._current_language = language
            self._job_started_at = time.monotonic()
            self._state = (
                "transcribing"
                if (provider == "groq" or self._model is not None)
                else "loading_model"
            )
            try:
                full_path = self._recordings_dir / rel_path
                if not full_path.is_file():
                    continue
                while True:
                    self._db.set_transcript(rel_path, status="running", language=language or "")
                    try:
                        if provider == "groq":
                            detected_lang, text = await self._transcribe_groq(full_path, language)
                        else:
                            detected_lang, text = await loop.run_in_executor(
                                None,
                                self._transcribe_sync,
                                full_path,
                                language,
                            )
                        break
                    except GroqRateLimitError as rl:
                        wait_s = rl.retry_after_seconds
                        self._state = "rate_limited"
                        self._last_summary = (
                            f"Groq ASPH/rate limit hit on {rel_path}; waiting {wait_s}s before retry"
                        )
                        logger.warning("%s", self._last_summary)
                        self._db.set_transcript(rel_path, status="queued", error=str(rl)[:200])
                        await asyncio.sleep(wait_s)
                        self._state = "transcribing"
                self._db.set_transcript(
                    rel_path,
                    status="done",
                    language=detected_lang,
                    text=text,
                )
                elapsed = time.monotonic() - self._job_started_at
                self._completed_count += 1
                self._last_summary = (
                    f"{rel_path} [{detected_lang or '?'}] ({len(text)} chars, {elapsed:.1f}s)"
                )
                logger.info("Transcribed %s [%s] (%d chars)", rel_path, detected_lang, len(text))
            except Exception as exc:
                self._failed_count += 1
                self._last_summary = f"Error on {rel_path}: {exc}"
                logger.warning("Transcription failed for %s: %s", rel_path, exc)
                self._db.set_transcript(rel_path, status="error", error=str(exc)[:200])
            finally:
                self._current_file = None
                self._current_language = None
                self._job_started_at = None
                self._state = "idle"
                self._queue.task_done()
