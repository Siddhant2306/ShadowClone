"""Deepgram streaming recognition; Gnani remains the cloned speech provider."""

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlencode

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.diagnostics import emit
from .contracts import ProviderError, TranscriptEvent
from .vad import TurnDetector, silence_window_ms


class TurnTranscript:
    """Accumulate finalized segments until an utterance boundary, not each result."""

    def __init__(self, session_id: str = "", diarize: bool = False):
        self.parts = []
        self.seen = set()
        self.detector = TurnDetector(session_id)
        self.diarize = diarize
        self.speaker_id = None

    def feed(self, data):
        kind = data.get("type")
        if kind == "Error":
            raise ProviderError(
                "Deepgram recognition failed. Check backend configuration."
            )
        if kind == "SpeechStarted":
            event = self.detector.speech_started()
            return [TranscriptEvent(event.type, turn_id=event.turn_id)]
        if kind == "UtteranceEnd":
            return self._finish_turn()
        if kind != "Results":
            return []
        if not self.detector.turn_id:
            self.detector.speech_started()
        alternatives = data.get("channel", {}).get("alternatives", [])
        text = alternatives[0].get("transcript", "").strip() if alternatives else ""
        words = alternatives[0].get("words", []) if alternatives else []
        speakers = [word.get("speaker") for word in words if isinstance(word.get("speaker"), int)]
        speaker_id = max(set(speakers), key=speakers.count) if speakers else self.speaker_id
        if data.get("is_final"):
            segment = (data.get("start"), data.get("duration"))
            if segment not in self.seen:
                self.seen.add(segment)
                if text:
                    self.parts.append(text)
                    self.speaker_id = speaker_id
            text = ""
        combined = " ".join([*self.parts, *([text] if text else [])])
        if len(combined) > 4000:
            raise ProviderError("Please use shorter questions for live conversation.")
        if data.get("speech_final"):
            return self._finish_turn()
        return (
            [
                TranscriptEvent(
                    "partial", combined, turn_id=self.detector.turn_id, speaker_id=speaker_id
                )
            ]
            if combined
            else []
        )

    def finish(self, turn_id: str = ""):
        text = " ".join(self.parts)
        speaker_id = self.speaker_id
        self.parts.clear()
        self.speaker_id = None
        # Keep a bounded set to ignore duplicated final segments across boundaries.
        if len(self.seen) > 256:
            self.seen.clear()
        turn_id = turn_id or self.detector.turn_id or uuid.uuid4().hex
        self.detector.turn_id = ""
        return (
            [TranscriptEvent("final", text, uuid.uuid4().hex, turn_id=turn_id, speaker_id=speaker_id)]
            if text
            else []
        )

    def _finish_turn(self):
        if not self.detector.turn_id and not self.parts:
            return []
        self.detector.speech_ended()
        finalized = self.detector.turn_finalized()
        final = self.finish(finalized.turn_id)
        if not final:
            return []
        events = [
            TranscriptEvent("speech_ended", turn_id=finalized.turn_id),
            TranscriptEvent("turn_finalized", turn_id=finalized.turn_id),
        ]
        events.append(final[0])
        return events


class DeepgramSTT:
    def __init__(
        self,
        session_id: str,
        sample_rate: int = 16000,
        frame_samples: int = 512,
        connector=connect,
    ):
        self.session_id = session_id
        self.sample_rate = sample_rate
        self.frame_samples = frame_samples
        self.connector = connector
        self.socket = None
        self.closed = False

    async def events(
        self, audio: AsyncIterator[bytes]
    ) -> AsyncIterator[TranscriptEvent]:
        attempts = 0
        while not self.closed:
            sender = None
            connected_at = time.monotonic()
            try:
                key = os.getenv("DEEPGRAM_API_KEY", "").strip()
                if not key:
                    raise ProviderError("Configure DEEPGRAM_API_KEY on the backend.")
                params = urlencode(
                    {
                        "model": "nova-3",
                        "language": "multi",
                        "encoding": "linear16",
                        "sample_rate": self.sample_rate,
                        "channels": 1,
                        "interim_results": "true",
                        "endpointing": silence_window_ms(),
                        "utterance_end_ms": max(1000, silence_window_ms() + 200),
                        "vad_events": "true",
                        "smart_format": "true",
                        **({"diarize": "true"} if self.diarize else {}),
                    }
                )
                self.socket = await self.connector(
                    "wss://api.deepgram.com/v1/listen?" + params,
                    additional_headers={"Authorization": "Token " + key},
                    open_timeout=10,
                    close_timeout=2,
                    max_size=65536,
                    max_queue=8,
                )
                transcript = TurnTranscript(self.session_id, diarize=self.diarize)
                yield TranscriptEvent("connected")

                async def send_audio() -> None:
                    async for frame in audio:
                        if len(frame) != self.frame_samples * 2:
                            raise ProviderError(
                                f"Audio must be {self.frame_samples}-sample PCM16 frames."
                            )
                        await self.socket.send(frame)

                sender = asyncio.create_task(send_audio())
                while not self.closed:
                    receive = asyncio.create_task(self.socket.recv())
                    try:
                        done, _ = await asyncio.wait(
                            {sender, receive}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if sender in done:
                            await sender
                            return
                        raw = receive.result()
                    finally:
                        if not receive.done():
                            receive.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await receive
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ProviderError("Malformed STT event.")
                    for event in transcript.feed(data):
                        yield event
            except (ConnectionClosed, OSError, TimeoutError) as exc:
                if self.closed:
                    return
                if time.monotonic() - connected_at > 30:
                    attempts = 0
                attempts += 1
                if attempts > 3:
                    raise ProviderError(
                        "Speech recognition disconnected repeatedly. Please reconnect."
                    ) from exc
                emit(
                    "realtime.stt.reconnect",
                    session_id=self.session_id,
                    attempt=attempts,
                )
                yield TranscriptEvent("reconnecting")
                await asyncio.sleep(min(0.25 * 2**attempts, 2))
            except InvalidStatus as exc:
                raise ProviderError(
                    "Deepgram rejected STT access. Check key scope, balance and concurrent-session limits."
                ) from exc
            except (ValueError, TypeError) as exc:
                raise ProviderError("Malformed Deepgram STT response.") from exc
            finally:
                if sender:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
                if self.socket:
                    await self.socket.close()
                    self.socket = None

    async def close(self) -> None:
        self.closed = True
        if self.socket:
            await self.socket.close()
