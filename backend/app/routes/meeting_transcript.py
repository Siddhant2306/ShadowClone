"""Standalone live meeting transcription with provider speaker diarization."""

import asyncio
import hashlib
import os
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from app.config import ALLOWED_ORIGINS
from app.database import engine
from app.models.auth import LoginSession
from app.realtime.contracts import ProviderError
from app.realtime.deepgram import DeepgramSTT

router = APIRouter(tags=["meeting transcript"])


def authenticated(token: str) -> bool:
    if not token:
        return False
    with Session(engine) as db:
        login = db.get(LoginSession, hashlib.sha256(token.encode()).hexdigest())
        return bool(login and login.expires > time.time())


@router.websocket("/api/meeting-transcript/media")
async def meeting_transcript_media(socket: WebSocket):
    if (
        socket.headers.get("origin") not in ALLOWED_ORIGINS
        or socket.query_params.get("consent") != "yes"
        or os.getenv("REALTIME_ENABLED", "false").lower() != "true"
        or not os.getenv("DEEPGRAM_API_KEY", "").strip()
        or not await asyncio.to_thread(authenticated, socket.cookies.get("shadow_session", ""))
    ):
        await socket.close(code=1008)
        return

    await socket.accept()
    audio: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=160)
    stt = DeepgramSTT("meeting-transcript-" + str(time.time_ns()), diarize=True)

    async def audio_frames():
        while True:
            frame = await audio.get()
            if frame is None:
                return
            yield frame

    async def recognize():
        async for event in stt.events(audio_frames()):
            await socket.send_json({
                "type": event.kind,
                "text": event.text,
                "speaker_id": event.speaker_id,
            })

    recognizer = asyncio.create_task(recognize())
    try:
        fmt = {
            "sample_rate": int(os.getenv("REALTIME_INPUT_SAMPLE_RATE", "16000")),
            "frame_samples": int(os.getenv("REALTIME_INPUT_FRAME_SAMPLES", "512")),
        }
        await socket.send_json({"type": "ready", **fmt})
        while True:
            if recognizer.done():
                await recognizer
                return
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                frame = message["bytes"]
                if len(frame) != fmt["frame_samples"] * 2:
                    raise ProviderError("The browser sent an invalid audio frame.")
                try:
                    audio.put_nowait(frame)
                except asyncio.QueueFull as exc:
                    raise ProviderError("Audio processing fell behind. Stop and restart the transcript.") from exc
            elif message.get("text") == "stop":
                break
    except WebSocketDisconnect:
        pass
    except ProviderError as exc:
        try:
            await socket.send_json({"type": "error", "message": str(exc)})
        except Exception:
            pass
    finally:
        await stt.close()
        recognizer.cancel()
        await asyncio.gather(recognizer, return_exceptions=True)
        try:
            await socket.close()
        except Exception:
            pass
