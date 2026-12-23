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


class TurnTranscript:
    """Accumulate finalized segments until an utterance boundary, not each result."""

    def __init__(self):
        self.parts = []
        self.seen = set()

    def feed(self, data):
        kind = data.get("type")
        if kind == "Error":
            raise ProviderError(
                "Deepgram recognition failed. Check backend configuration."
            )
        if kind == "SpeechStarted":
            return [TranscriptEvent("speech_start")]
        if kind == "UtteranceEnd":
            return self.finish()
        if kind != "Results":
            return []
        alternatives = data.get("channel", {}).get("alternatives", [])
        text = alternatives[0].get("transcript", "").strip() if alternatives else ""
        if data.get("is_final"):
            segment = (data.get("start"), data.get("duration"))
            if segment not in self.seen:
                self.seen.add(segment)
                if text:
                    self.parts.append(text)
            text = ""
        combined = " ".join([*self.parts, *([text] if text else [])])
        if len(combined) > 4000:
            raise ProviderError("Please use shorter questions for live conversation.")
        if data.get("speech_final"):
            return self.finish()
        return [TranscriptEvent("partial", combined)] if combined else []

    def finish(self):
        text = " ".join(self.parts)
        self.parts.clear()
        # Keep a bounded set to ignore duplicated final segments across boundaries.
        if len(self.seen) > 256:
            self.seen.clear()
        return [TranscriptEvent("final", text, uuid.uuid4().hex)] if text else []


class DeepgramSTT:
    def __init__(self, session_id: str, sample_rate: int = 16000, connector=connect):
        self.session_id = session_id
        self.sample_rate = sample_rate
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
                        "endpointing": 500,
                        "utterance_end_ms": 1000,
                        "vad_events": "true",
                        "smart_format": "true",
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
                transcript = TurnTranscript()
                yield TranscriptEvent("connected")

                async def send_audio() -> None:
                    async for frame in audio:
                        if len(frame) != 1024:
                            raise ProviderError("Audio must be 1024-byte PCM frames.")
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
