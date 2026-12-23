from app.realtime.deepgram import DeepgramSTT
import asyncio
import contextlib
import os
import struct
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import ALLOWED_ORIGINS
from app.database import database
from app.dependencies import account
from app.diagnostics import emit
from app.realtime import repository
from app.realtime.contracts import ProviderError
from app.realtime.engine import ConversationEngine
from app.realtime.providers import GnaniTTS
from app.realtime.reasoning import StreamingReasoner

router = APIRouter(tags=["realtime"])
SUPPORTED_INPUT_RATES = {8000, 16000, 24000, 32000, 44100, 48000}


def audio_format() -> dict[str, Any]:
    try:
        sample_rate = int(os.getenv("REALTIME_INPUT_SAMPLE_RATE", "16000"))
        frame_samples = int(os.getenv("REALTIME_INPUT_FRAME_SAMPLES", "512"))
    except ValueError as exc:
        raise HTTPException(503, "Real-time PCM format settings must be integers.") from exc
    if sample_rate not in SUPPORTED_INPUT_RATES:
        raise HTTPException(503, "Unsupported REALTIME_INPUT_SAMPLE_RATE.")
    if not 128 <= frame_samples <= 2048:
        raise HTTPException(503, "REALTIME_INPUT_FRAME_SAMPLES must be between 128 and 2048.")
    return {
        "sample_rate": sample_rate,
        "channels": 1,
        "sample_format": "pcm_s16le",
        "frame_samples": frame_samples,
    }


def enabled() -> bool:
    return os.getenv("REALTIME_ENABLED", "false").lower() == "true"


class CreateSession(BaseModel):
    participants_consented: bool = False
    context: str = Field(default="", max_length=8000)


@router.get("/api/realtime/config")
def config(uid=Depends(account)):
    return {
        "enabled": enabled(),
        "transport": "websocket",
        "stt_partial_results": True,
        "stt_provider": "deepgram",
        "reasoning_provider": "gnani",
        "reasoning_model": os.getenv("GNANI_LLM_MODEL", "evon-v3.5"),
        "voice_model": "vachana-vc-v1",
        "telephony": "requires_provider_configuration",
        "audio_format": audio_format(),
    }


@router.post("/api/realtime/sessions")
def create_session(
    body: CreateSession, uid=Depends(account), db: Session = Depends(database)
):
    if not enabled():
        raise HTTPException(503, "Set REALTIME_ENABLED=true on the backend.")
    if not body.participants_consented:
        raise HTTPException(
            422, "Consent to the disclosed AI conversation is required."
        )
    if not os.getenv("GNANI_API_KEY", "").strip():
        raise HTTPException(503, "Configure GNANI_API_KEY for real-time reasoning and TTS.")
    if not os.getenv("DEEPGRAM_API_KEY", "").strip():
        raise HTTPException(503, "Configure DEEPGRAM_API_KEY on the backend.")
    try:
        fmt = audio_format()
        return {
            "id": repository.create(db, uid, body.context.strip()),
            "audio_format": fmt,
        }
    except ProviderError as exc:
        raise HTTPException(409, str(exc)) from exc


class BrowserTransport:
    def __init__(self, socket: WebSocket):
        self.socket = socket
        self.lock = asyncio.Lock()

    async def event(self, kind: str, **data: Any) -> None:
        async with self.lock:
            await self.socket.send_json({"type": kind, **data})

    async def audio(self, generation: int, sequence: int, pcm: bytes) -> None:
        async with self.lock:
            # Big-endian generation + sequence, then little-endian PCM16 samples.
            await self.socket.send_bytes(struct.pack("!II", generation, sequence) + pcm)


@router.websocket("/api/realtime/sessions/{cid}/media")
async def media(socket: WebSocket, cid: str):
    if not enabled() or socket.headers.get("origin") not in ALLOWED_ORIGINS:
        await socket.close(code=1008)
        return
    token = socket.cookies.get("shadow_session", "")
    state = (
        await run_in_threadpool(repository.load_identity, cid, token) if token else None
    )
    if not state:
        await socket.close(code=1008)
        return
    manager = socket.app.state.realtime_sessions
    transport = BrowserTransport(socket)

    async def persist(rows):
        await run_in_threadpool(repository.append_transcript, cid, rows)

    fmt = audio_format()
    engine = ConversationEngine(
        cid,
        state["user_id"],
        "browser_realtime",
        state["context"],
        DeepgramSTT(
            cid,
            sample_rate=fmt["sample_rate"],
            frame_samples=fmt["frame_samples"],
        ),
        StreamingReasoner(),
        GnaniTTS(state["embedding"]),
        transport,
        persist,
        input_sample_rate=fmt["sample_rate"],
        input_frame_samples=fmt["frame_samples"],
    )
    registered = claimed = completed = False
    expected_input_sequence = 1
    expected_session = bytes.fromhex(cid) if len(cid) == 32 else b""
    await socket.accept()
    try:
        manager.add(engine)
        registered = True
        claimed = await run_in_threadpool(repository.claim, cid)
        if not claimed:
            raise ProviderError("This session is already active or has ended.")
        hindi = any(
            word
            in str(state["context"]["profile"].get("preferred_languages", "")).lower()
            for word in ("hindi", "hinglish")
        )
        disclosure = (
            "नमस्ते। मैं मालिक का कृत्रिम बुद्धिमत्ता सहायक हूँ और उनकी अनुमति से इस आवाज़ में बात कर रहा हूँ।"
            if hindi
            else "Hello. I'm the owner's AI assistant, speaking in their cloned voice with permission."
        )
        await engine.start(disclosure)
        deadline = min(time.time() + 900, state["expires"])
        while time.time() < deadline:
            if engine.failure:
                raise ProviderError(engine.failure)
            try:
                message = await asyncio.wait_for(
                    socket.receive(), min(30, max(0.1, deadline - time.time()))
                )
            except TimeoutError:
                continue
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                packet = message["bytes"]
                if len(packet) < 20 or not expected_session:
                    raise ProviderError("Malformed session audio packet.")
                if packet[:16] != expected_session:
                    raise ProviderError("Audio packet session ID does not match.")
                sequence = struct.unpack("!I", packet[16:20])[0]
                if sequence != expected_input_sequence:
                    raise ProviderError("Audio packet sequence is missing or out of order.")
                expected_input_sequence += 1
                await engine.feed(packet[20:])
                continue
            raw = message.get("text", "")
            if len(raw) > 1024:
                raise ProviderError("Control message is too large.")
            import json

            try:
                command = json.loads(raw)
            except ValueError as exc:
                raise ProviderError("Invalid control message.") from exc
            if not isinstance(command, dict):
                raise ProviderError("Invalid control message.")
            kind = command.get("type")
            if kind == "stop":
                completed = True
                break
            if kind == "interrupt" and engine.disclosed:
                if command.get("cause") == "user_speech":
                    await engine.speech_started("browser_vad")
                else:
                    await engine.interrupt("participant")
            elif kind == "speech_pause" and engine.disclosed:
                await engine.speech_paused()
            elif kind == "played":
                generation, sequence = command.get("generation"), command.get(
                    "sequence"
                )
                if type(generation) is int and type(sequence) is int:
                    await engine.played_audio(generation, sequence)
            elif (
                kind == "playback_started"
                and command.get("generation") == engine.generation
            ):
                await engine.playback_started(command["generation"])
            elif kind == "playback_stopped":
                latency_ms = command.get("latency_ms")
                if isinstance(latency_ms, (int, float)):
                    engine.metrics["interruption_to_playback_stop_ms"] = latency_ms
                emit(
                    "realtime.playback.stopped",
                    session_id=cid,
                    generation=command.get("generation"),
                    latency_ms=latency_ms,
                )
        else:
            completed = True
            await transport.event(
                "error",
                message="Session duration or login limit reached. Start a new session.",
            )
    except WebSocketDisconnect:
        pass
    except ProviderError as exc:
        await transport.event("error", message=str(exc))
    except Exception as exc:
        emit("realtime.transport.error", session_id=cid, error_type=type(exc).__name__)
        with contextlib.suppress(Exception):
            await transport.event(
                "error", message="Real-time session failed. Check backend diagnostics."
            )
    finally:
        if registered:
            await manager.remove(cid)
        else:
            await engine.close()
        if claimed:
            await run_in_threadpool(repository.finish, cid, completed)
        with contextlib.suppress(Exception):
            await socket.close()
