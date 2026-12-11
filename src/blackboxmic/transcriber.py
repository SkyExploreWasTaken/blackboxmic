"""Background Whisper transcription worker for finalized recordings."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
from pathlib import Path
import subprocess
from typing import Any

import numpy as np

from blackboxmic.config import TranscriptionConfig
from blackboxmic.db import Database

logger = logging.getLogger("blackboxmic.transcriber")


class TranscriptionWorker:
    """Runs faster-whisper in a background thread queue without blocking streaming."""

    def __init__(
        self,
        config: TranscriptionConfig,
        recordings_dir: Path,
        db: Database,
    ) -> None:
        self._config = config
        self._recordings_dir = recordings_dir
        self._db = db
        self._queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._model: Any = None

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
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

    def enqueue(self, rel_path: str, language: str | None = None) -> None:
        if not self.enabled:
            return
        lang = None if not language or language == "auto" else language
        self._db.set_transcript(rel_path, status="queued", language=lang or "")
        self._queue.put_nowait((rel_path, lang))

    def _get_model(self) -> Any:
        if self._model is None:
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
        segments, info = model.transcribe(
            audio,
            language=language,
            vad_filter=True,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        detected_lang = getattr(info, "language", "") or (language or "")
        return detected_lang, text

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            rel_path, language = await self._queue.get()
            try:
                full_path = self._recordings_dir / rel_path
                if not full_path.is_file():
                    continue
                self._db.set_transcript(rel_path, status="running", language=language or "")
                detected_lang, text = await loop.run_in_executor(
                    None,
                    self._transcribe_sync,
                    full_path,
                    language,
                )
                self._db.set_transcript(
                    rel_path,
                    status="done",
                    language=detected_lang,
                    text=text,
                )
                logger.info("Transcribed %s [%s] (%d chars)", rel_path, detected_lang, len(text))
            except Exception as exc:
                logger.warning("Transcription failed for %s: %s", rel_path, exc)
                self._db.set_transcript(rel_path, status="error", error=str(exc)[:200])
            finally:
                self._queue.task_done()
