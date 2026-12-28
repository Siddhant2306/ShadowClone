"""Opt-in PAID voice-provider test; never runs with ordinary pytest."""

import asyncio
import os

import pytest


@pytest.mark.skipif(
    os.getenv("RUN_REALTIME_INTEGRATION") != "1",
    reason="Explicit paid-provider opt-in required",
)
def test_real_clone_stream_and_stt_handshake():
    from sqlalchemy.orm import Session
    from app.database import engine
    from app.models import Voice
    from app.realtime.providers import GnaniTTS
    from app.realtime.deepgram import DeepgramSTT
    from app.realtime.engine import PCMInput

    uid = os.environ["REALTIME_TEST_USER_ID"]
    with Session(engine) as db:
        voice = db.get(Voice, uid)
        assert voice is not None, "Enroll the selected user's voice first"
        embedding = voice.embedding

    async def scenario():
        tts, stt = GnaniTTS(embedding), DeepgramSTT(
            "integration-check", sample_rate=16000
        )
        # TTS audio + STT handshake only; this is not a live microphone latency test.
        try:
            audio = [
                chunk
                async for chunk in tts.synthesize(
                    "Hello. This is a short streaming connection test."
                )
            ]
            assert audio and sum(map(len, audio)) > 0
            input_audio = PCMInput()
            async for event in stt.events(input_audio):
                if event.kind == "connected":
                    break
        finally:
            await tts.close()
            await stt.close()

    asyncio.run(asyncio.wait_for(scenario(), 60))
