"""Resident GPU-backed IndicConformer streaming transcription adapter."""

import asyncio
import re
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

MODEL_ID = "ai4bharat/indic-conformer-600m-multilingual"
SUPPORTED_LANGUAGES = {
    "as", "bn", "brx", "doi", "gu", "hi", "kn", "kok", "ks", "mai", "ml",
    "mni", "mr", "ne", "or", "pa", "sa", "sat", "sd", "ta", "te", "ur",
}
SAMPLE_RATE = 16_000
FRAME_SAMPLES = 512
MAX_WINDOW_SECONDS = 15.0
PARTIAL_INTERVAL_SECONDS = 4.0
END_SILENCE_SECONDS = 0.75
VAD_RMS_THRESHOLD = 0.012


@dataclass(frozen=True)
class TranscriptUpdate:
    kind: str
    text: str = ""
    speaker_id: int | None = None


class IndicConformerTranscriber:
    """Loads the model once and runs CTC decoding on the CUDA execution provider."""

    def __init__(self):
        import onnxruntime as ort
        import torch
        from transformers import AutoModel

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is unavailable. Install the GPU dependencies and NVIDIA driver.")
        if "CUDAExecutionProvider" not in ort.get_available_providers():
            raise RuntimeError("ONNX Runtime has no CUDA provider; refusing to load the model on CPU.")
        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()

        self.torch = torch
        self.device = torch.device("cuda:0")
        self.model = AutoModel.from_pretrained(
            MODEL_ID,
            trust_remote_code=True,
            token=None,
        )
        self.model = self.model.to(self.device)
        self.model.eval()
        sessions = getattr(self.model, "models", {})
        for session in sessions.values():
            if session is not None and "CUDAExecutionProvider" not in session.get_providers():
                raise RuntimeError("An IndicConformer model component did not load on CUDA.")
        self.inference_lock = threading.Lock()

        # Warm both the CUDA context and CTC path before marking the model ready.
        with torch.inference_mode(), self.inference_lock:
            self.model(torch.zeros((1, SAMPLE_RATE), device=self.device), "hi", "ctc")
            torch.cuda.synchronize(self.device)

        properties = torch.cuda.get_device_properties(self.device)
        self.device_name = properties.name
        self.vram_total_gb = round(properties.total_memory / (1024**3), 1)

    def _decode(self, pcm: bytes, language: str) -> str:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        waveform = self.torch.from_numpy(audio).unsqueeze(0).to(self.device)
        with self.inference_lock, self.torch.inference_mode():
            output = self.model(waveform, language, "ctc")
            self.torch.cuda.synchronize(self.device)
        if isinstance(output, (tuple, list)):
            output = output[0]
        if isinstance(output, str):
            return output.strip()
        return str(output).strip()

    async def events(
        self, audio_frames: AsyncIterator[bytes], language: str
    ) -> AsyncIterator[TranscriptUpdate]:
        import numpy as np

        if language not in SUPPORTED_LANGUAGES:
            raise ValueError("Select one of the supported Indic languages.")

        buffer = bytearray()
        speaking = False
        silence_samples = 0
        last_partial_at = time.monotonic()
        max_bytes = int(SAMPLE_RATE * MAX_WINDOW_SECONDS) * 2
        overlap_bytes = int(SAMPLE_RATE * 0.75) * 2
        end_silence_samples = int(SAMPLE_RATE * END_SILENCE_SECONDS)
        has_overlap = False
        final_context: list[str] = []

        def remove_overlap(text: str, update_context: bool = False) -> str:
            nonlocal final_context
            words = text.split()
            skip = 0
            if has_overlap and final_context:
                normalize = lambda value: re.sub(r"\W+", "", value, flags=re.UNICODE).casefold()
                previous = [normalize(word) for word in final_context[-12:]]
                current = [normalize(word) for word in words[:12]]
                for size in range(min(len(previous), len(current)), 0, -1):
                    if previous[-size:] == current[:size]:
                        skip = size
                        break
            output = " ".join(words[skip:])
            if update_context:
                final_context = (final_context + words[skip:])[-12:]
            return output

        async for frame in audio_frames:
            samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
            voiced = float(np.sqrt(np.mean(samples * samples))) >= VAD_RMS_THRESHOLD
            if voiced and not speaking:
                speaking = True
                silence_samples = 0
                buffer.clear()
                has_overlap = False
                last_partial_at = time.monotonic()
            if speaking:
                buffer.extend(frame)
                silence_samples = 0 if voiced else silence_samples + len(samples)

                if len(buffer) >= max_bytes:
                    text = await asyncio.to_thread(self._decode, bytes(buffer[:max_bytes]), language)
                    if text:
                        text = remove_overlap(text, update_context=True)
                        if text:
                            yield TranscriptUpdate("final", text)
                    remainder = buffer[max_bytes - overlap_bytes:]
                    buffer = bytearray(remainder)
                    has_overlap = True
                    last_partial_at = time.monotonic()

                now = time.monotonic()
                if buffer and now - last_partial_at >= PARTIAL_INTERVAL_SECONDS:
                    text = await asyncio.to_thread(self._decode, bytes(buffer[-max_bytes:]), language)
                    if text:
                        partial = remove_overlap(text)
                        if partial:
                            yield TranscriptUpdate("partial", partial)
                    last_partial_at = now

                if silence_samples >= end_silence_samples:
                    if buffer:
                        text = await asyncio.to_thread(self._decode, bytes(buffer[-max_bytes:]), language)
                        if text:
                            text = remove_overlap(text, update_context=True)
                            if text:
                                yield TranscriptUpdate("final", text)
                    buffer.clear()
                    speaking = False
                    silence_samples = 0
                    has_overlap = False

        if speaking and buffer:
            text = await asyncio.to_thread(self._decode, bytes(buffer[-max_bytes:]), language)
            if text:
                text = remove_overlap(text, update_context=True)
                if text:
                    yield TranscriptUpdate("final", text)

    async def close(self) -> None:
        # Deliberately retain the loaded model for the lifetime of the application.
        return None


def create_transcriber() -> IndicConformerTranscriber:
    return IndicConformerTranscriber()
