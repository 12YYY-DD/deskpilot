"""Layer 0: Local CPU-only INT8 Speech Recognition (PyAV in-memory decode + faster-whisper).

Design invariants:
- Zero external ffmpeg.exe dependency: decodes Feishu .opus / .ogg / .wav / .m4a audio bytes
  completely in memory via PyAV (`av`) and resamples to 16 kHz mono float32 PCM.
- Zero persistent GPU VRAM: strictly enforces `device="cpu"` and `compute_type="int8"` on
  CTranslate2 (`faster-whisper`), keeping RTX 4060 VRAM usage at 0 MB.
- Automatic local-cache-first loading with HuggingFace mirror (`https://hf-mirror.com`) fallback.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import av
import numpy as np

from deskpilot.config import ASRConfig, REPO_ROOT

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
DEFAULT_ZH_PROMPT = (
    "以下是普通话桌面操控指令，常见词汇：网易云音乐、QQ音乐、播放音乐、暂停播放、下一首、"
    "微信、QQ、飞书、学习通、信号与系统、作业、逐一截图、Antigravity、新建对话、新建会话、"
    "记事本、计算器、浏览器、Edge、Chrome、Steam、星铁、原神、截屏、任务状态、"
    "音量、静音、屏幕亮度、蓝牙、夜间模式、快捷设置、Edge浏览器、看视频、下载到本地、上传文件。"
)


@dataclass(slots=True)
class ASRResult:
    text: str
    language: str
    language_probability: float
    audio_duration_sec: float
    decode_ms: float
    transcribe_ms: float
    total_ms: float
    model_size: str


def decode_audio_bytes_to_16k_mono_float32(
    audio_bytes: bytes,
    *,
    format_hint: str | None = None,
) -> tuple[np.ndarray, float]:
    """Decode arbitrary audio bytes (.opus/.ogg/.wav/.mp3/.m4a) in memory to 16kHz mono float32."""
    if not audio_bytes:
        raise ValueError("audio_bytes must not be empty")

    open_kwargs: dict[str, Any] = {"mode": "r"}
    if format_hint:
        open_kwargs["format"] = format_hint

    def _decode_with(kwargs: dict[str, Any]) -> tuple[np.ndarray, float]:
        bio = io.BytesIO(audio_bytes)
        with av.open(bio, **kwargs) as container:
            if not container.streams.audio:
                raise ValueError("No audio stream found in input bytes")
            stream = container.streams.audio[0]
            resampler = av.audio.resampler.AudioResampler(
                format="fltp",
                layout="mono",
                rate=TARGET_SAMPLE_RATE,
            )

            chunks: list[np.ndarray] = []
            for frame in container.decode(stream):
                resampled = resampler.resample(frame)
                if resampled is None:
                    continue
                frames = resampled if isinstance(resampled, list) else [resampled]
                for rf in frames:
                    arr = np.asarray(rf.to_ndarray(), dtype=np.float32).reshape(-1)
                    if arr.size > 0:
                        chunks.append(arr)

            # Flush resampler tail so trailing syllables are never clipped
            flushed = resampler.resample(None)
            if flushed is not None:
                frames = flushed if isinstance(flushed, list) else [flushed]
                for rf in frames:
                    arr = np.asarray(rf.to_ndarray(), dtype=np.float32).reshape(-1)
                    if arr.size > 0:
                        chunks.append(arr)

        if not chunks:
            return np.zeros(0, dtype=np.float32), 0.0

        pcm = np.ascontiguousarray(np.concatenate(chunks), dtype=np.float32)
        np.clip(pcm, -1.0, 1.0, out=pcm)
        duration = float(pcm.size) / float(TARGET_SAMPLE_RATE)
        return pcm, duration

    try:
        return _decode_with(open_kwargs)
    except Exception:
        if format_hint:
            # Retry with auto-probing if explicit format hint mismatched container wrapper
            return _decode_with({"mode": "r"})
        raise


def encode_pcm_to_ogg_opus_bytes(
    pcm_float32: np.ndarray,
    sample_rate: int = 16000,
    bit_rate: int = 32000,
) -> bytes:
    """Encode 1D float32 mono PCM into a standard Ogg-Opus (.opus) byte stream via PyAV libopus."""
    arr = np.asarray(pcm_float32, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        raise ValueError("pcm_float32 must not be empty")

    # Opus supports 48000 / 24000 / 16000 / 12000 / 8000 Hz; Ogg-Opus standard is 48000 Hz
    opus_rate = 48000
    bio = io.BytesIO()
    with av.open(bio, mode="w", format="ogg") as container:
        stream = container.add_stream("libopus", rate=opus_rate)
        stream.bit_rate = bit_rate
        stream.layout = "mono"

        resampler = av.audio.resampler.AudioResampler(
            format="s16",
            layout="mono",
            rate=opus_rate,
        )

        # Feed in 20ms frames at source sample_rate
        frame_samples = max(1, sample_rate // 50)
        pts = 0
        for start in range(0, arr.size, frame_samples):
            chunk = arr[start : start + frame_samples]
            in_frame = av.AudioFrame.from_ndarray(
                np.ascontiguousarray(chunk.reshape(1, -1), dtype=np.float32),
                format="fltp",
                layout="mono",
            )
            in_frame.sample_rate = sample_rate
            in_frame.pts = pts
            pts += chunk.size

            out_frames = resampler.resample(in_frame)
            if out_frames is None:
                continue
            for rf in (out_frames if isinstance(out_frames, list) else [out_frames]):
                for packet in stream.encode(rf):
                    container.mux(packet)

        # Flush resampler and encoder
        tail = resampler.resample(None)
        if tail is not None:
            for rf in (tail if isinstance(tail, list) else [tail]):
                for packet in stream.encode(rf):
                    container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)

    return bio.getvalue()


def _set_hf_endpoint(endpoint: str) -> None:
    if endpoint:
        os.environ["HF_ENDPOINT"] = endpoint
    else:
        os.environ.pop("HF_ENDPOINT", None)

    # huggingface_hub caches ENDPOINT at import time; sync it dynamically if already loaded
    try:
        import huggingface_hub.constants as hf_const

        hf_const.ENDPOINT = endpoint or "https://huggingface.co"
    except Exception:
        pass


class LocalASR:
    """Lazy-loaded CPU INT8 faster-whisper wrapper with zero GPU VRAM guarantee."""

    def __init__(self, config: ASRConfig | None = None, *, base_dir: Path = REPO_ROOT) -> None:
        self.config = config or ASRConfig()
        if self.config.device != "cpu":
            raise ValueError("LocalASR strictly requires device='cpu' (0 MB GPU VRAM rule).")
        self._base_dir = base_dir
        self._model_dir = self.config.resolved_model_dir(base_dir)
        self._model: Any = None
        self._load_lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def model_dir(self) -> Path:
        return self._model_dir

    def _ensure_model_loaded(self) -> Any:
        if self._model is not None:
            return self._model

        with self._load_lock:
            if self._model is not None:
                return self._model

            self._model_dir.mkdir(parents=True, exist_ok=True)

            # Configure mirror & silence harmless Windows symlink warning BEFORE importing faster_whisper
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            preferred_endpoint = os.environ.get("HF_ENDPOINT") or self.config.hf_endpoint
            if preferred_endpoint:
                _set_hf_endpoint(preferred_endpoint)

            from faster_whisper import WhisperModel

            common_kwargs: dict[str, Any] = {
                "device": "cpu",
                "compute_type": self.config.compute_type,
                "cpu_threads": self.config.cpu_threads,
                "download_root": str(self._model_dir),
            }

            # 1. Try offline local cache first (0 network roundtrips once downloaded)
            try:
                self._model = WhisperModel(
                    self.config.model_size,
                    local_files_only=True,
                    **common_kwargs,
                )
                logger.info(
                    "[ASR] Loaded cached CPU INT8 model '%s' from %s",
                    self.config.model_size,
                    self._model_dir,
                )
                return self._model
            except Exception:
                pass

            # 2. Download via preferred mirror / HF_ENDPOINT, then fallback to official HuggingFace
            endpoints_to_try: list[str] = []
            if preferred_endpoint:
                endpoints_to_try.append(preferred_endpoint)
            if "https://hf-mirror.com" not in endpoints_to_try:
                endpoints_to_try.append("https://hf-mirror.com")
            if "https://huggingface.co" not in endpoints_to_try:
                endpoints_to_try.append("https://huggingface.co")

            last_exc: Exception | None = None
            for ep in endpoints_to_try:
                try:
                    _set_hf_endpoint(ep)
                    logger.info(
                        "[ASR] Downloading faster-whisper '%s' (CPU INT8) via %s -> %s",
                        self.config.model_size,
                        ep,
                        self._model_dir,
                    )
                    self._model = WhisperModel(
                        self.config.model_size,
                        local_files_only=False,
                        **common_kwargs,
                    )
                    return self._model
                except Exception as exc:
                    last_exc = exc
                    logger.warning("[ASR] Download via %s failed: %s", ep, exc)

            raise RuntimeError(
                f"Failed to load faster-whisper model '{self.config.model_size}' "
                f"in {self._model_dir}: {last_exc}"
            ) from last_exc

    def warmup(self) -> None:
        """Explicitly pre-load the CPU INT8 Whisper model."""
        self._ensure_model_loaded()

    def transcribe_bytes(
        self,
        audio_bytes: bytes,
        *,
        language: str | None = None,
        format_hint: str | None = None,
        initial_prompt: str | None = DEFAULT_ZH_PROMPT,
    ) -> ASRResult:
        """Decode audio bytes in memory via PyAV and transcribe on CPU INT8."""
        t_total0 = time.perf_counter()

        t_dec0 = time.perf_counter()
        pcm, duration_sec = decode_audio_bytes_to_16k_mono_float32(
            audio_bytes, format_hint=format_hint
        )
        decode_ms = (time.perf_counter() - t_dec0) * 1000.0

        if pcm.size == 0:
            total_ms = (time.perf_counter() - t_total0) * 1000.0
            return ASRResult(
                text="",
                language=language or self.config.language,
                language_probability=0.0,
                audio_duration_sec=0.0,
                decode_ms=decode_ms,
                transcribe_ms=0.0,
                total_ms=total_ms,
                model_size=self.config.model_size,
            )

        model = self._ensure_model_loaded()

        t_tr0 = time.perf_counter()
        lang = language if language is not None else (self.config.language or None)
        segments, info = model.transcribe(
            pcm,
            language=lang,
            beam_size=self.config.beam_size,
            vad_filter=self.config.vad_filter,
            initial_prompt=initial_prompt,
        )
        parts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
        text = "".join(parts) if (lang == "zh") else " ".join(parts)
        transcribe_ms = (time.perf_counter() - t_tr0) * 1000.0
        total_ms = (time.perf_counter() - t_total0) * 1000.0

        return ASRResult(
            text=text.strip(),
            language=str(getattr(info, "language", lang or "")),
            language_probability=float(getattr(info, "language_probability", 0.0)),
            audio_duration_sec=duration_sec,
            decode_ms=decode_ms,
            transcribe_ms=transcribe_ms,
            total_ms=total_ms,
            model_size=self.config.model_size,
        )

    async def transcribe_bytes_async(
        self,
        audio_bytes: bytes,
        *,
        language: str | None = None,
        format_hint: str | None = None,
        initial_prompt: str | None = DEFAULT_ZH_PROMPT,
    ) -> ASRResult:
        """Async wrapper running CPU INT8 decode & inference on a worker thread."""
        return await asyncio.to_thread(
            self.transcribe_bytes,
            audio_bytes,
            language=language,
            format_hint=format_hint,
            initial_prompt=initial_prompt,
        )
