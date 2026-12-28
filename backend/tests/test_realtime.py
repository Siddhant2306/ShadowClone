import asyncio
import base64
import json

import httpx
import pytest

from app.realtime.contracts import ProviderError, TranscriptEvent
from app.realtime.engine import ConversationEngine, PCMInput, SessionManager
from app.realtime.phrases import PhraseSegmenter
from app.realtime.providers import GnaniSTT, GnaniTTS
from app.realtime.reasoning import SpeechJSON, StreamingReasoner
from app.realtime.speculation import is_complete_thought
from app.realtime.telephony import TelephoneAdapter


def run(task):
    return asyncio.run(task)


def test_phrases_keep_decimal_abbreviation_and_hindi():
    segmenter = PhraseSegmenter(min_words=3)
    chunks = [
        "Ask Dr.",
        " Smith for 3.",
        "14 units, then ask tomorrow.",
        " यह एक उपयोगी जवाब है।",
    ]
    phrases = []
    for chunk in chunks:
        phrases += segmenter.feed(chunk)
    phrases += segmenter.feed("", final=True)
    assert "Dr. Smith" in " ".join(phrases)
    assert any("3.14" in phrase for phrase in phrases)
    assert not any(
        phrase.endswith("Dr.") or phrase.endswith("3.") for phrase in phrases
    )
    assert phrases[-1].endswith("।")


def test_incremental_json_unescapes_hindi_and_validates_header():
    value = {
        "requires_approval": False,
        "confidence": 0.95,
        "reason": "Known",
        "response_text": 'नमस्ते। A quote: "hello".',
    }
    source = json.dumps(value, ensure_ascii=True)
    parser = SpeechJSON()
    output = "".join(parser.feed(char) for char in source)
    assert output == value["response_text"]
    assert parser.finish().confidence == 0.95
    with pytest.raises(ProviderError):
        SpeechJSON().feed('{"response_text":"unsafe before approval"}')


class FakeTTS:
    def __init__(self):
        self.closed = False
        self.phrases = []

    async def synthesize(self, text):
        self.phrases.append(text)
        yield b"\0\0" * 40
        await asyncio.sleep(0)
        yield b"\1\0" * 40

    async def close(self):
        self.closed = True


class FakeSTT:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.closed = False

    async def events(self, audio):
        yield TranscriptEvent("connected")
        while True:
            yield await self.queue.get()

    async def close(self):
        self.closed = True


class FakeReasoner:
    def __init__(self):
        self.contexts = []
        self.closed = False
        self.confidence = 0.9
        self.requires_approval = False

    async def stream(self, context):
        self.contexts.append(context)
        yield "Here is a useful answer to your question. "
        await asyncio.sleep(0)
        yield "This is a second useful sentence."

    async def close(self):
        self.closed = True


class FakeMedia:
    def __init__(self, acknowledge=True):
        self.engine = None
        self.events = []
        self.packets = []
        self.first_audio = asyncio.Event()
        self.acknowledge = acknowledge

    async def event(self, kind, **data):
        self.events.append((kind, data))

    async def audio(self, generation, sequence, pcm):
        self.packets.append((generation, sequence, pcm))
        self.first_audio.set()
        if self.acknowledge:
            await self.engine.played_audio(generation, sequence)


async def make_engine(identity="a", acknowledge=True):
    media, stt, tts, reasoner = (
        FakeMedia(acknowledge),
        FakeSTT(),
        FakeTTS(),
        FakeReasoner(),
    )
    stored = []

    async def persist(rows):
        stored.extend(rows)

    engine = ConversationEngine(
        identity,
        identity,
        "browser_realtime",
        {"profile": {"name": identity}, "memories": []},
        stt,
        reasoner,
        tts,
        media,
        persist,
    )
    media.engine = engine
    engine.persistence_task = asyncio.create_task(engine._persist_loop())
    return engine, media, stored


def test_audio_starts_before_model_finishes_and_order_is_preserved():
    async def scenario():
        engine, media, stored = await make_engine()

        async def stream(context):
            yield "Here is the first complete spoken sentence. "
            await asyncio.wait_for(media.first_audio.wait(), 1)
            yield "Now this is the next spoken sentence."

        engine.reasoner.stream = stream
        await engine.begin_turn("Explain the plan")
        await asyncio.wait_for(engine.generation_task, 2)
        assert [packet[1] for packet in media.packets] == [1, 2, 3, 4]
        await engine.close()
        assert len([row for row in stored if row["role"] == "assistant"]) == 2
        assert any(event[0] == "turn_complete" for event in media.events)

    run(scenario())


def test_interrupt_cancels_tts_and_does_not_save_unplayed_speech():
    async def scenario():
        engine, media, stored = await make_engine(acknowledge=False)
        canceled = asyncio.Event()

        async def synthesize(text):
            try:
                yield b"\0\0" * 10
                await asyncio.Event().wait()
            finally:
                canceled.set()

        engine.tts.synthesize = synthesize
        await engine.begin_turn("Explain the plan")
        await asyncio.wait_for(media.first_audio.wait(), 1)
        old_generation = engine.generation
        await engine.interrupt()
        assert canceled.is_set()
        await engine.played_audio(old_generation, 1)
        assert engine.played == 0
        await engine.close()
        assert not [row for row in stored if row["role"] == "assistant"]

    run(scenario())


def test_sessions_are_isolated_and_cleanup():
    async def scenario():
        manager = SessionManager()
        first, _, _ = await make_engine("first")
        second, _, _ = await make_engine("second")
        manager.add(first)
        manager.add(second)
        await asyncio.gather(
            first.begin_turn("First question"), second.begin_turn("Second question")
        )
        await asyncio.gather(first.generation_task, second.generation_task)
        assert first.reasoner.contexts[0]["profile"]["name"] == "first"
        assert second.reasoner.contexts[0]["profile"]["name"] == "second"
        assert "First question" not in str(second.history)
        await manager.close()
        assert not manager.sessions
        assert first.tts.closed and second.stt.closed

    run(scenario())


def test_empty_transcripts_duplicate_segments_and_bounded_history():
    async def scenario():
        engine, media, stored = await make_engine()
        engine.stt_task = asyncio.create_task(engine._listen())
        await engine.stt.queue.put(TranscriptEvent("final", "  "))
        await engine.stt.queue.put(TranscriptEvent("partial", "working"))
        await engine.stt.queue.put(TranscriptEvent("final", "Question", "unique"))
        await engine.stt.queue.put(TranscriptEvent("final", "Question", "unique"))
        await asyncio.sleep(0.03)
        assert len(engine.reasoner.contexts) == 1
        assert any(e[0] == "partial_transcript" for e in media.events)
        for index in range(200):
            await engine.record("user", str(index))
        assert len(engine.history) == 24
        await engine.close()

    run(scenario())


class FakeSocket:
    def __init__(self, events):
        self.events = asyncio.Queue()
        for event in events:
            self.events.put_nowait(event)
        self.sent = []
        self.closed = False

    async def recv(self):
        item = await self.events.get()
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True


def test_gnani_clone_streaming_contract_and_connection_reuse(monkeypatch):
    monkeypatch.setenv("GNANI_API_KEY", "test-only")

    async def scenario():
        audio = base64.b64encode(b"\1\0" * 10).decode()
        socket = FakeSocket(
            [
                {"type": "audio", "data": {"chunk_index": 1, "audio": audio}},
                {"type": "complete", "data": {"is_final": True}},
            ]
            * 2
        )
        connections = []

        async def connect(url, **options):
            connections.append(url)
            assert options["additional_headers"]["X-API-Key-ID"] == "test-only"
            return socket

        tts = GnaniTTS(
            {"embedding": "private", "shape": [1, 768], "dtype": "test"},
            connector=connect,
        )
        assert (
            b"".join([part async for part in tts.synthesize("Hello.")]) == b"\1\0" * 10
        )
        _ = [part async for part in tts.synthesize("Again.")]
        assert len(connections) == 1
        payload = json.loads(socket.sent[0])
        assert payload["model"] == "vachana-vc-v1"
        assert payload["speaker_embedding"]["embedding"] == "private"
        assert payload["audio_config"]["container"] == "raw"
        await tts.close()

    run(scenario())


def test_stt_final_events_and_reconnection(monkeypatch):
    monkeypatch.setenv("GNANI_API_KEY", "test-only")

    async def scenario():
        sockets = [
            FakeSocket([{"type": "connected"}, OSError("offline")]),
            FakeSocket(
                [
                    {"type": "connected"},
                    {"type": "speech_start"},
                    {"type": "processing"},
                    {"type": "transcript", "text": "Hello", "segment_id": "one"},
                ]
            ),
        ]
        count = 0

        async def connect(url, **options):
            nonlocal count
            assert url.endswith("/stt/v3/stream")
            assert options["additional_headers"]["model"] == "prisma-v3.0"
            count += 1
            return sockets[count - 1]

        stt = GnaniSTT("session", connector=connect)
        received = []
        async for event in stt.events(PCMInput()):
            received.append(event.kind)
            if event.kind == "final":
                assert event.text == "Hello"
                break
        await stt.close()
        assert received == [
            "connected",
            "reconnecting",
            "connected",
            "speech_start",
            "processing",
            "final",
        ]
        assert count == 2

    run(scenario())


def test_telephony_rejects_unconfigured_admission():
    async def scenario():
        adapter = TelephoneAdapter(SessionManager())
        with pytest.raises(ProviderError, match="not configured"):
            await adapter.admit(b"unsigned", {}, FakeMedia(), FakeReasoner(), None)

    run(scenario())


def test_authorized_telephone_uses_shared_engine_and_disconnects(monkeypatch):
    from app.realtime import telephony
    from app.realtime.telephony import AuthorizedCall

    async def scenario():
        manager = SessionManager()
        media = FakeMedia()
        stored = []

        async def authorize(payload, headers):
            assert payload == b"verified-gateway-call"
            return AuthorizedCall(
                "call1",
                "owner",
                "caller",
                {"profile": {}, "memories": []},
                {"embedding": "enrolled"},
                "Hello. I am the owner's AI assistant.",
            )

        async def persist(rows):
            stored.extend(rows)

        monkeypatch.setattr(telephony, "DeepgramSTT", lambda *a, **kw: FakeSTT())
        monkeypatch.setattr(telephony, "GnaniTTS", lambda *a, **kw: FakeTTS())
        adapter = TelephoneAdapter(manager, authorize)
        engine = await adapter.admit(
            b"verified-gateway-call", {}, media, FakeReasoner(), persist
        )
        media.engine = engine
        await asyncio.wait_for(engine.generation_task, 1)
        assert engine.mode == "telephone_realtime"
        assert isinstance(engine, ConversationEngine)
        await adapter.disconnected("call1")
        assert not manager.sessions

    run(scenario())


def test_input_backpressure_and_empty_voice_failure(monkeypatch):
    async def scenario():
        engine, _, _ = await make_engine()
        engine.listening = engine.disclosed = True
        for _ in range(8):
            await engine.feed(b"\0" * 1024)
        with pytest.raises(ProviderError, match="too slow"):
            await engine.feed(b"\0" * 1024)
        await engine.close()
        socket = FakeSocket([{"type": "complete", "data": {"is_final": True}}])

        async def connect(*args, **kwargs):
            return socket

        monkeypatch.setenv("GNANI_API_KEY", "test-only")
        tts = GnaniTTS({}, connector=connect)
        with pytest.raises(ProviderError, match="no audio"):
            _ = [chunk async for chunk in tts.synthesize("Hello")]
        assert socket.closed

    run(scenario())


def test_copied_streaming_question_never_yields_speech(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")

    async def scenario():
        from test_reasoning import FakeStream

        question = "Tell me about the newest tools for software development?"
        source = json.dumps(
            {
                "requires_approval": False,
                "confidence": 0.9,
                "reason": "Copied",
                "response_text": question,
            }
        )
        events = [
            json.dumps({"message": {"content": char}, "done": False}) for char in source
        ]
        events.append(json.dumps({"done": True}))
        monkeypatch.setattr(
            httpx.AsyncClient, "stream", lambda *a, **kw: FakeStream(events)
        )
        reasoner = StreamingReasoner()
        emitted = []
        with pytest.raises(ProviderError, match="repeated"):
            async for text in reasoner.stream({"question": question}):
                emitted.append(text)
        assert emitted == []
        await reasoner.close()

    run(scenario())


def test_warmup_loads_model_without_a_prompt(monkeypatch):
    async def scenario():
        calls = []

        async def post(client, url, **kwargs):
            calls.append(kwargs["json"])
            assert url.endswith("/api/generate")
            return httpx.Response(
                200, json={"done": True}, request=httpx.Request("POST", url)
            )

        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        reasoner = StreamingReasoner()
        reasoner.start_warmup()
        reasoner.start_warmup()
        await reasoner.warmup_task
        assert len(calls) == 1
        assert "prompt" not in calls[0]
        assert calls[0]["keep_alive"] == "30m"
        await reasoner.close()

    run(scenario())


def test_streaming_llm_uses_hard_prompt_and_approval_gate(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("LLM_MODEL", "qwen3:4b")

    async def scenario():
        from test_reasoning import FakeStream

        output = json.dumps(
            {
                "requires_approval": True,
                "confidence": 0.9,
                "reason": "Unapproved",
                "response_text": "I promise to pay.",
            }
        )

        def stream(*args, **kwargs):
            assert (
                "VOICE OUTPUT OPTIMIZATION" in kwargs["json"]["messages"][0]["content"]
            )
            assert list(kwargs["json"]["format"]["properties"])[-1] == "response_text"
            return FakeStream(
                [json.dumps({"message": {"content": output}, "done": True})]
            )

        monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
        reasoner = StreamingReasoner()
        text = "".join(
            [part async for part in reasoner.stream({"question": "Can you pay?"})]
        )
        assert "confirmation" in text
        assert "promise" not in text
        await reasoner.close()

    run(scenario())


def test_speculative_answer_starts_before_final_without_audio_or_storage():
    async def scenario():
        engine, media, stored = await make_engine()
        await engine.prepare_draft("Can you explain this project")
        await asyncio.sleep(0.3)
        assert len(engine.reasoner.contexts) == 1
        assert not media.packets and not stored
        await engine.begin_turn("Can you explain this project?")
        await asyncio.wait_for(engine.generation_task, 2)
        assert len(engine.reasoner.contexts) == 1
        assert engine.metrics["draft_reused"] == 1
        assert media.packets
        await engine.close()

    run(scenario())


def test_complete_interim_can_commit_at_natural_pause_and_reconcile_final():
    async def scenario():
        engine, media, stored = await make_engine()
        model_continue = asyncio.Event()

        async def stream(context):
            engine.reasoner.contexts.append(context)
            yield "Here is a useful first answer sentence. "
            await model_continue.wait()
            yield "This is the rest of the answer."

        engine.reasoner.stream = stream
        engine.speech_active = True
        engine.user_turn_started_at = asyncio.get_running_loop().time()
        await engine.prepare_draft("Can you tell me what Shadow Clone does")
        await asyncio.sleep(0.3)
        draft = engine.draft
        assert draft is not None

        await engine.speech_paused()
        await asyncio.wait_for(media.first_audio.wait(), 1)
        assert not draft.completed.is_set()
        model_continue.set()
        await asyncio.wait_for(engine.generation_task, 2)

        assert engine.early_turn is not None
        assert any(event[0] == "early_committed" for event in media.events)
        assert engine.metrics["early_commit"] == 1
        await engine.begin_turn("Can you tell me what Shadow Clone does?")
        assert engine.early_turn is None
        assert len(engine.reasoner.contexts) == 1
        await engine.close()
        assert any(row.get("early") is False for row in stored if row["role"] == "user")

    run(scenario())


def test_incomplete_interim_waits_for_final_transcript():
    async def scenario():
        engine, media, _ = await make_engine()
        engine.speech_active = True
        await engine.prepare_draft("Can you tell me what Shadow Clone does and also")
        await asyncio.sleep(0.3)
        draft = engine.draft
        assert draft is not None
        await draft.wait_complete(1)

        await engine.speech_paused()
        await asyncio.sleep(0.3)
        assert engine.early_turn is None
        assert not media.packets

        await engine.begin_turn("Can you tell me what Shadow Clone does and also what it includes?")
        await asyncio.wait_for(engine.generation_task, 2)
        await engine.close()

    run(scenario())


def test_early_commit_rejects_low_confidence_drafts():
    async def scenario():
        engine, media, _ = await make_engine()
        engine.reasoner.confidence = 0.4
        engine.speech_active = True
        await engine.prepare_draft("Can you tell me what Shadow Clone does")
        await asyncio.sleep(0.3)
        draft = engine.draft
        assert draft is not None
        await draft.wait_complete(1)

        await engine.speech_paused()
        await asyncio.sleep(0.3)
        assert engine.early_turn is None
        assert not media.packets
        await engine.close()

    run(scenario())


def test_speech_resuming_after_early_commit_cancels_old_audio():
    async def scenario():
        engine, media, stored = await make_engine(acknowledge=False)
        engine.speech_active = True
        await engine.prepare_draft("Can you tell me what Shadow Clone does")
        await asyncio.sleep(0.3)
        draft = engine.draft
        assert draft is not None
        await draft.wait_complete(1)

        await engine.speech_paused()
        await asyncio.wait_for(media.first_audio.wait(), 1)
        old_generation = engine.generation
        await engine.speech_started("browser_vad")
        assert engine.generation == old_generation + 1
        await engine.played_audio(old_generation, 1)
        assert engine.played == 0
        assert engine.tts.closed
        await engine.close()
        assert not [row for row in stored if row["role"] == "assistant"]

    run(scenario())


def test_incomplete_phrase_is_not_considered_a_complete_thought():
    assert is_complete_thought("Can you tell me what Shadow Clone does?")
    assert not is_complete_thought("Can you tell me")
    assert not is_complete_thought("Can you tell me what Shadow Clone does and also...")
    assert not is_complete_thought("Can you tell me what Shadow Clone does because")


def test_incomplete_final_keeps_listening_and_joins_the_continuation():
    async def scenario():
        engine, _, stored = await make_engine()
        await engine.begin_turn("Can you tell me what Shadow Clone does and also")
        assert engine.pending_incomplete_text
        assert not engine.reasoner.contexts

        await engine.begin_turn("what it includes?")
        await asyncio.wait_for(engine.generation_task, 2)
        assert (
            engine.reasoner.contexts[0]["question"]
            == "Can you tell me what Shadow Clone does and also what it includes?"
        )
        await engine.close()
        assert any(
            row["content"].endswith("what it includes?")
            for row in stored
            if row["role"] == "user"
        )

    run(scenario())


def test_new_interim_revision_cancels_pending_early_commit():
    async def scenario():
        engine, media, _ = await make_engine()
        engine.speech_active = True
        await engine.prepare_draft("Can you tell me what Shadow Clone does")
        await asyncio.sleep(0.3)
        await engine.draft.wait_complete(1)
        await engine.speech_paused()
        await engine.prepare_draft("Can you tell me what Shadow Clone can do")
        await asyncio.sleep(0.3)

        assert engine.early_turn is None
        assert not media.packets
        assert engine.draft is not None
        await engine.close()

    run(scenario())


def test_changed_final_discards_draft_and_interrupt_cancels_pending_work():
    async def scenario():
        engine, media, stored = await make_engine()
        await engine.prepare_draft("Can you explain this project")
        await asyncio.sleep(0.3)
        draft = engine.draft
        await engine.begin_turn("Can you explain this project's costs instead?")
        await asyncio.wait_for(engine.generation_task, 2)
        assert len(engine.reasoner.contexts) == 2
        assert draft.task.done()
        assert "draft_reused" not in engine.metrics
        await engine.prepare_draft("Here is another unfinished question")
        await engine.interrupt()
        await asyncio.sleep(0.3)
        assert engine.draft is None
        assert len(engine.reasoner.contexts) == 2
        await engine.close()

    run(scenario())


def test_deepgram_aggregates_segments_and_waits_for_speech_final():
    from app.realtime.deepgram import TurnTranscript

    transcript = TurnTranscript()

    def result(text, final=False, end=False, start=0):
        return {
            "type": "Results",
            "start": start,
            "duration": 1,
            "is_final": final,
            "speech_final": end,
            "channel": {"alternatives": [{"transcript": text}]},
        }

    assert transcript.feed(result("Tell me"))[0].kind == "partial"
    assert transcript.feed(result("Tell me", True))[0].text == "Tell me"
    assert (
        transcript.feed(result("about this project", start=1))[0].text
        == "Tell me about this project"
    )
    final = transcript.feed(result("about this project", True, True, 1))
    assert final[0].kind == "final"
    assert final[0].text == "Tell me about this project"
    assert transcript.feed({"type": "UtteranceEnd"}) == []


def test_deepgram_socket_uses_interims_and_pcm_without_gnani_credentials(monkeypatch):
    from app.realtime.deepgram import DeepgramSTT

    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-only")

    async def scenario():
        class Socket:
            async def close(self):
                pass

        async def connect(url, **options):
            assert "interim_results=true" in url and "language=multi" in url
            assert "sample_rate=16000" in url and "encoding=linear16" in url
            assert options["additional_headers"] == {"Authorization": "Token test-only"}
            return Socket()

        stt = DeepgramSTT("test", connector=connect)
        events = stt.events(PCMInput())
        assert (await anext(events)).kind == "connected"
        await events.aclose()
        await stt.close()

    run(scenario())
