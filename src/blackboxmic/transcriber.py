"""Background Whisper transcription worker for finalized recordings."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from contextlib import suppress
import json
import logging
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from aiohttp import ClientSession, FormData

from blackboxmic.config import TranscriptionConfig
from blackboxmic.crypto_io import decrypt_recording_bytes, is_encrypted_file
from blackboxmic.db import Database

logger = logging.getLogger("blackboxmic.transcriber")

_RETRY_IN_RE = re.compile(
    r"(?:try again|retry)\s+in\s+(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?",
    re.IGNORECASE,
)
_REPEATED_TAIL_RE = re.compile(r"(?:\b(\S+)\b)(?:\s+\1){8,}.*$", re.DOTALL)


def _clean_transcript_text(text: str) -> str:
    """Strip pathological LLM repetition loops (e.g. '1000000000 1000000000 ...')."""
    return _REPEATED_TAIL_RE.sub("", text).strip()


class GroqRateLimitError(RuntimeError):
    """Raised when a cloud provider rejects a request due to quota/rate limits (413/429)."""

    def __init__(self, message: str, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class TransientProviderError(RuntimeError):
    """Raised on temporary 503 busy/empty responses; retries the same provider without failover."""

    def __init__(self, message: str, retry_after_seconds: int = 45) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def _parse_retry_after(header_val: str | None, body: str, *, default_seconds: int = 600) -> int:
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
    return default_seconds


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
        self._provider_cooldown_until: dict[str, float] = {}
        self._log_lines: deque[str] = deque(maxlen=500)
        self._log_handler: _MemoryLogHandler | None = None

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    def get_logs(self) -> list[str]:
        return list(self._log_lines)

    def get_enabled_providers(self) -> list[str]:
        raw = self._db.get_setting("transcription_providers")
        if raw is not None and raw.strip():
            selected = [
                p.strip().lower()
                for p in raw.split(",")
                if p.strip().lower() in {"groq", "gemini", "local"}
            ]
            if selected:
                deduped: list[str] = []
                for p in selected:
                    if p not in deduped:
                        deduped.append(p)
                return deduped
        val = (self._db.get_setting("transcription_provider") or self._config.provider).strip().lower()
        if val in {"groq", "gemini"}:
            return [val] + [p for p in ("groq", "gemini") if p != val]
        return ["local"]

    def get_provider(self) -> str:
        return self.get_enabled_providers()[0]

    def get_groq_api_key(self) -> str:
        val = self._db.get_setting("groq_api_key")
        if val is not None:
            return val.strip()
        return self._config.groq_api_key.strip()

    def get_gemini_api_key(self) -> str:
        val = self._db.get_setting("gemini_api_key")
        if val is not None:
            return val.strip()
        return self._config.gemini_api_key.strip()

    def get_local_model(self) -> str:
        return (self._db.get_setting("local_model") or self._config.model_size).strip()

    def get_groq_model(self) -> str:
        return (self._db.get_setting("groq_model") or self._config.groq_model).strip()

    def get_gemini_model(self) -> str:
        return (self._db.get_setting("gemini_model") or self._config.gemini_model).strip()

    def get_status(self) -> dict[str, Any]:
        elapsed = (
            round(time.monotonic() - self._job_started_at, 1)
            if self._job_started_at is not None
            else None
        )
        provider = self.get_provider()
        enabled_providers = self.get_enabled_providers()
        if provider == "groq":
            model_name, dev_name, comp_name = self.get_groq_model(), "groq-api", "cloud"
        elif provider == "gemini":
            model_name, dev_name, comp_name = self.get_gemini_model(), "gemini-api", "cloud"
        else:
            model_name, dev_name, comp_name = (
                self.get_local_model(),
                self._config.device,
                self._config.compute_type,
            )
        return {
            "enabled": self._config.enabled,
            "provider": provider,
            "enabled_providers": enabled_providers,
            "groq_configured": bool(self.get_groq_api_key()),
            "gemini_configured": bool(self.get_gemini_api_key()),
            "state": self._state,
            "model_size": model_name,
            "device": dev_name,
            "compute_type": comp_name,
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
        desired = self.get_local_model()
        if self._model is None or getattr(self, "_loaded_local_model", None) != desired:
            self._state = "loading_model"
            from faster_whisper import WhisperModel

            logger.info(
                "Loading WhisperModel(%s, device=%s, compute_type=%s)",
                desired,
                self._config.device,
                self._config.compute_type,
            )
            self._model = WhisperModel(
                desired,
                device=self._config.device,
                compute_type=self._config.compute_type,
            )
            self._loaded_local_model = desired
        return self._model

    def _decode_audio_16k(self, full_path: Path) -> Any:
        import numpy as np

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
        groq_model = self.get_groq_model()
        form.add_field("model", groq_model)
        form.add_field("response_format", "verbose_json")
        if language:
            form.add_field("language", language)

        logger.info("Transcribing %s via Groq (%s)", full_path.name, groq_model)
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

    async def _transcribe_gemini(self, full_path: Path, language: str | None) -> tuple[str, str]:
        api_key = self.get_gemini_api_key()
        if not api_key:
            raise RuntimeError("Gemini provider selected but no Google AI Studio API key is configured")

        if is_encrypted_file(full_path):
            if self._master_key is None:
                raise RuntimeError("Encrypted recording requires storage.encryption_key")
            audio_bytes = decrypt_recording_bytes(full_path, self._master_key)
        else:
            audio_bytes = full_path.read_bytes()

        lang_hint = f" The audio language is '{language}'." if language else ""
        prompt = (
            "Transcribe this audio recording verbatim. Do not summarize, translate, or repeat words."
            f"{lang_hint} Output the ISO-639-1 language code on the first line as 'LANGUAGE: <code>', "
            "then a blank line, then the verbatim transcript."
        )

        gemini_model = self.get_gemini_model()
        logger.info("Transcribing %s via Google AI Studio (%s)", full_path.name, gemini_model)
        async with ClientSession() as http:
            if len(audio_bytes) <= 14 * 1024 * 1024:
                audio_part: dict[str, Any] = {
                    "inline_data": {
                        "mime_type": "audio/ogg",
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                }
            else:
                upload_url = f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={api_key}"
                async with http.post(
                    upload_url,
                    headers={
                        "X-Goog-Upload-Protocol": "raw",
                        "Content-Type": "audio/ogg",
                    },
                    data=audio_bytes,
                ) as up_resp:
                    up_body = await up_resp.text()
                    if up_resp.status == 503:
                        raise TransientProviderError(f"Gemini upload HTTP 503: {up_body[:200]}", 45)
                    if up_resp.status == 429:
                        wait_s = _parse_retry_after(
                            up_resp.headers.get("Retry-After"), up_body, default_seconds=65
                        )
                        raise GroqRateLimitError(f"Gemini upload HTTP 429: {up_body[:200]}", wait_s)
                    if up_resp.status not in (200, 201):
                        raise RuntimeError(f"Gemini upload HTTP {up_resp.status}: {up_body[:200]}")
                    up_json = await up_resp.json()
                    file_uri = up_json["file"]["uri"]
                    audio_part = {"file_data": {"mime_type": "audio/ogg", "file_uri": file_uri}}

            gen_url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{gemini_model}:generateContent?key={api_key}"
            )
            req_payload = {
                "contents": [{"parts": [audio_part, {"text": prompt}]}],
                "generationConfig": {"temperature": 0.0},
            }
            async with http.post(gen_url, json=req_payload) as resp:
                body = await resp.text()
                if resp.status == 503:
                    raise TransientProviderError(
                        f"Gemini API HTTP 503: {body[:200]}",
                        retry_after_seconds=45,
                    )
                if resp.status == 429:
                    wait_s = _parse_retry_after(
                        resp.headers.get("Retry-After"), body, default_seconds=65
                    )
                    raise GroqRateLimitError(
                        f"Gemini API HTTP 429: {body[:200]}",
                        retry_after_seconds=wait_s,
                    )
                if resp.status != 200:
                    raise RuntimeError(f"Gemini API HTTP {resp.status}: {body[:200]}")
                data = await resp.json()

        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
        )
        detected_lang = language or ""
        text = raw_text
        if raw_text.upper().startswith("LANGUAGE:"):
            first_line, _, rest = raw_text.partition("\n")
            detected_lang = first_line.split(":", 1)[1].strip() or detected_lang
            text = rest.strip()
        text = _clean_transcript_text(text)
        if not text:
            raise TransientProviderError("Gemini returned empty transcript", retry_after_seconds=45)
        return detected_lang, text

    def _available_cloud_providers(self, enabled_cloud: list[str]) -> list[str]:
        now = time.monotonic()
        candidates: list[str] = []
        for p in enabled_cloud:
            if p == "groq" and not self.get_groq_api_key():
                continue
            if p == "gemini" and not self.get_gemini_api_key():
                continue
            if self._provider_cooldown_until.get(p, 0.0) <= now:
                candidates.append(p)
        return candidates

    def _configured_cloud_providers(self, enabled_cloud: list[str]) -> list[str]:
        return [
            p
            for p in enabled_cloud
            if (p == "groq" and self.get_groq_api_key())
            or (p == "gemini" and self.get_gemini_api_key())
        ]

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            rel_path, language = await self._queue.get()
            enabled = self.get_enabled_providers()
            cloud_enabled = [p for p in enabled if p in ("groq", "gemini")]
            local_enabled = "local" in enabled
            preferred = enabled[0]
            self._current_file = rel_path
            self._current_language = language
            self._job_started_at = time.monotonic()
            self._state = (
                "transcribing"
                if (cloud_enabled or self._model is not None)
                else "loading_model"
            )
            try:
                full_path = self._recordings_dir / rel_path
                if not full_path.is_file():
                    continue
                while True:
                    self._db.set_transcript(rel_path, status="running", language=language or "")
                    if not cloud_enabled:
                        detected_lang, text = await loop.run_in_executor(
                            None,
                            self._transcribe_sync,
                            full_path,
                            language,
                        )
                        break

                    candidates = self._available_cloud_providers(cloud_enabled)
                    if not candidates:
                        if local_enabled:
                            detected_lang, text = await loop.run_in_executor(
                                None,
                                self._transcribe_sync,
                                full_path,
                                language,
                            )
                            break
                        now = time.monotonic()
                        configured = self._configured_cloud_providers(cloud_enabled)
                        if not configured:
                            raise RuntimeError(f"Provider '{preferred}' selected but no API key is configured")
                        next_ready = min(self._provider_cooldown_until.get(p, now) for p in configured)
                        wait_s = max(1, int(next_ready - now) + 1)
                        self._state = "rate_limited"
                        self._last_summary = (
                            f"All configured cloud providers rate-limited; waiting {wait_s}s"
                        )
                        logger.warning("%s", self._last_summary)
                        self._db.set_transcript(rel_path, status="queued", error=self._last_summary)
                        await asyncio.sleep(wait_s)
                        self._state = "transcribing"
                        continue

                    provider = candidates[0]
                    try:
                        if provider == "groq":
                            detected_lang, text = await self._transcribe_groq(full_path, language)
                        else:
                            detected_lang, text = await self._transcribe_gemini(full_path, language)
                        break
                    except TransientProviderError as tr_err:
                        wait_s = tr_err.retry_after_seconds
                        self._state = "rate_limited"
                        self._last_summary = (
                            f"{provider} busy/transient error on {rel_path}; waiting {wait_s}s on {provider}"
                        )
                        logger.warning("%s", self._last_summary)
                        self._db.set_transcript(rel_path, status="queued", error=str(tr_err)[:200])
                        await asyncio.sleep(wait_s)
                        self._state = "transcribing"
                        continue
                    except GroqRateLimitError as rl:
                        wait_s = rl.retry_after_seconds
                        self._provider_cooldown_until[provider] = time.monotonic() + wait_s
                        next_candidates = self._available_cloud_providers(cloud_enabled)
                        if next_candidates:
                            logger.warning(
                                "%s rate-limited on %s (%ds cooldown); switching to %s",
                                provider,
                                rel_path,
                                wait_s,
                                next_candidates[0],
                            )
                            continue
                        if local_enabled:
                            logger.warning(
                                "%s rate-limited on %s (%ds cooldown); falling back to local",
                                provider,
                                rel_path,
                                wait_s,
                            )
                            detected_lang, text = await loop.run_in_executor(
                                None,
                                self._transcribe_sync,
                                full_path,
                                language,
                            )
                            break
                        now = time.monotonic()
                        configured = self._configured_cloud_providers(cloud_enabled)
                        min_wait = max(
                            1,
                            min(int(self._provider_cooldown_until.get(p, now) - now) + 1 for p in configured),
                        )
                        self._state = "rate_limited"
                        self._last_summary = (
                            f"All providers in cooldown on {rel_path}; waiting {min_wait}s before retry"
                        )
                        logger.warning("%s", self._last_summary)
                        self._db.set_transcript(rel_path, status="queued", error=str(rl)[:200])
                        await asyncio.sleep(min_wait)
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
