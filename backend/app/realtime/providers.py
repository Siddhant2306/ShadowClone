"""Official Gnani WebSocket contracts; existing clone model/embedding preserved."""

import asyncio
import base64
import contextlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.diagnostics import emit
from app.services.speech import spoken_text
from .contracts import ProviderError, TranscriptEvent


def api_key() -> str:
    key = os.getenv("GNANI_API_KEY", "").strip()
    if not key:
        raise ProviderError("Configure GNANI_API_KEY on the backend.")
    return key


class GnaniSTT:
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
                self.socket = await self.connector(
                    "wss://api.vachana.ai/stt/v3/stream",
                    additional_headers={
                        "x-api-key-id": api_key(),
                        "language_code": os.getenv(
                            "REALTIME_STT_LANGUAGE", "hi-IN,en-IN"
                        ),
                        "model": "prisma-v3.0",
                        "x-sample-rate": str(self.sample_rate),
                        "format": "verbatim",
                        "x-api-request-id": uuid.uuid4().hex,
                        "x-min-silence-ms": "500",
                        "x-min-speech-ms": "150",
                        "x-max-speech-s": "25",
                        "x-idle-timeout-sec": "300",
                    },
                    open_timeout=10,
                    close_timeout=2,
                    max_size=65536,
                    max_queue=8,
                )
                ready = json.loads(await asyncio.wait_for(self.socket.recv(), 10))
                if ready.get("type") != "connected":
                    raise ProviderError(
                        "Gnani streaming STT refused this configuration."
                    )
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
                    kind = data.get("type")
                    if kind in {"speech_start", "processing"}:
                        yield TranscriptEvent(kind)
                    elif kind == "transcript":
                        text = data.get("text")
                        if not isinstance(text, str) or len(text) > 4000:
                            yield TranscriptEvent("invalid_transcript")
                            continue
                        yield TranscriptEvent(
                            "final",
                            text.strip(),
                            str(data.get("segment_id", "")),
                            data.get("latency"),
                        )
                    elif kind == "error":
                        # No replay: repeating old audio after reconnect could duplicate a turn.
                        raise ProviderError(
                            "Gnani streaming STT reported an error. Please reconnect."
                        )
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
                    "Gnani rejected STT access. Check key scope, balance and concurrent-session limits."
                ) from exc
            except (ValueError, TypeError) as exc:
                raise ProviderError("Malformed Gnani STT response.") from exc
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


class GnaniTTS:
    def __init__(self, embedding: dict, connector=connect):
        self.embedding = embedding
        self.connector = connector
        self.socket = None

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        text = spoken_text(text)
        if not text:
            return
        try:
            if self.socket is None:
                self.socket = await self.connector(
                    "wss://api.vachana.ai/api/v1/tts",
                    additional_headers={
                        "X-API-Key-ID": api_key(),
                        "Content-Type": "application/json",
                    },
                    open_timeout=10,
                    close_timeout=2,
                    max_size=2_000_000,
                    max_queue=4,
                )
            emit("realtime.tts.request", model="vachana-vc-v1", content={"text": text})
            await self.socket.send(
                json.dumps(
                    {
                        "text": text,
                        "model": "vachana-vc-v1",
                        "speaker_embedding": self.embedding,
                        "audio_config": {
                            "sample_rate": 24000,
                            "num_channels": 1,
                            "sample_width": 2,
                            "encoding": "linear_pcm",
                            "container": "raw",
                        },
                    },
                    ensure_ascii=False,
                )
            )
            last_index = -1
            pending = b""
            received_audio = False
            while True:
                event = json.loads(await asyncio.wait_for(self.socket.recv(), 30))
                if not isinstance(event, dict) or event.get("type") == "error":
                    raise ProviderError("Gnani could not stream the enrolled voice.")
                if event.get("type") not in {"audio", "complete"}:
                    continue
                data = event.get("data", {})
                encoded = data.get("audio", "")
                if encoded:
                    received_audio = True
                    index = data.get("chunk_index")
                    if not isinstance(index, int) or index <= last_index:
                        raise ProviderError("Out-of-order voice audio received.")
                    last_index = index
                    pending += base64.b64decode(encoded, validate=True)
                    # Preserve PCM alignment and bound transport packets to 85 ms.
                    while len(pending) >= 4096:
                        yield pending[:4096]
                        pending = pending[4096:]
                    if len(pending) >= 2:
                        end = len(pending) // 2 * 2
                        yield pending[:end]
                        pending = pending[end:]
                if event.get("type") == "complete" or data.get("is_final") is True:
                    if not received_audio:
                        raise ProviderError("Gnani returned no audio for this phrase.")
                    if pending:
                        raise ProviderError("Truncated PCM sample received.")
                    return
        except asyncio.CancelledError:
            await self.close()
            raise
        except (
            ConnectionClosed,
            InvalidStatus,
            OSError,
            TimeoutError,
            ValueError,
            TypeError,
        ) as exc:
            await self.close()
            emit(
                "realtime.tts.connection_failed",
                error_type=type(exc).__name__,
                status_code=(
                    exc.response.status_code
                    if isinstance(exc, InvalidStatus)
                    else None
                ),
            )
            raise ProviderError(
                "Cloned voice streaming failed; check Gnani access and connection."
            ) from exc
        except ProviderError:
            await self.close()
            raise

    async def close(self) -> None:
        socket, self.socket = self.socket, None
        if socket:
            await socket.close()
