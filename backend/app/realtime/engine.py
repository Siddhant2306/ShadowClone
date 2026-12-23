"""One isolated conversation engine for browser and authorized telephone media."""

import asyncio
import contextlib
import copy
from enum import Enum
import math
import os
import time
import uuid
from collections import deque
from typing import Any

from app.diagnostics import emit
from app.services.reply_quality import echoes_question
from .contracts import MediaTransport, Persist, ProviderError, Reasoner, STT, TTS
from .phrases import PhraseSegmenter
from .speculation import Draft, transcript_key
from .turns import ConversationTurnMixin
from .vad import silence_window_ms


def _integer_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ProviderError(f"{name} must be an integer.") from exc
    if not minimum <= value <= maximum:
        raise ProviderError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _confidence_setting() -> float:
    try:
        value = float(os.getenv("REALTIME_MIN_CONFIDENCE", "0.75"))
    except ValueError as exc:
        raise ProviderError("REALTIME_MIN_CONFIDENCE must be a number.") from exc
    if not 0 <= value <= 1:
        raise ProviderError("REALTIME_MIN_CONFIDENCE must be between 0 and 1.")
    return value


class PCMInput:
    """Reusable iterator: cancelling a socket sender doesn't close the input queue."""

    def __init__(self):
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        return await self.queue.get()

    def clear(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()


class EngineState(str, Enum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    USER_SPEAKING = "USER_SPEAKING"
    PROCESSING = "PROCESSING"
    AI_SPEAKING = "AI_SPEAKING"
    CLOSED = "CLOSED"


class ConversationEngine(ConversationTurnMixin):
    def __init__(
        self,
        session_id: str,
        user_id: str,
        mode: str,
        context: dict,
        stt: STT,
        reasoner: Reasoner,
        tts: TTS,
        transport: MediaTransport,
        persist: Persist,
        input_sample_rate: int = 16000,
        input_frame_samples: int = 512,
    ):
        self.id, self.user_id, self.mode = session_id, user_id, mode
        self.context = copy.deepcopy(context)
        self.history: deque[dict] = deque(
            self.context.pop("history", [])[-24:], maxlen=24
        )
        self.stt, self.reasoner, self.tts = stt, reasoner, tts
        self.transport, self.persist = transport, persist
        self.input_sample_rate = input_sample_rate
        self.input_frame_samples = input_frame_samples
        self.input = PCMInput()
        self.draft: Draft | None = None
        self.draft_timer: asyncio.Task | None = None
        self.partial_text = ""
        self.current_turn_id = ""
        self.pending_incomplete_text = ""
        self.pending_started_at: float | None = None
        self.transcript_revision = 0
        self.turn_revision_count = 0
        self.transcript_changed_at: float | None = None
        self.speech_active = False
        self.pause_started_at: float | None = None
        self.early_task: asyncio.Task | None = None
        self.final_task: asyncio.Task | None = None
        self.early_turn: dict[str, Any] | None = None
        self.user_turn_started_at: float | None = None
        self.state = EngineState.IDLE
        self.turn_state = "IDLE"
        self.stability_ms = _integer_setting(
            "REALTIME_STABILITY_MS", 250, 100, 1500
        )
        self.natural_pause_ms = _integer_setting(
            "REALTIME_NATURAL_PAUSE_MS", 350, 150, 1500
        )
        self.turn_silence_ms = silence_window_ms()
        self.speech_start_ms = _integer_setting(
            "REALTIME_SPEECH_START_MS", 40, 40, 300
        )
        self.final_wait_ms = _integer_setting(
            "REALTIME_FINAL_WAIT_MS", 100, 0, 1000
        )
        self.final_timeout_ms = _integer_setting(
            "REALTIME_FINAL_TIMEOUT_MS", 1800, 250, 15000
        )
        self.max_draft_ms = _integer_setting(
            "REALTIME_MAX_DRAFT_MS", 2500, 250, 15000
        )
        self.min_draft_chars = _integer_setting(
            "REALTIME_DRAFT_MIN_CHARS", 12, 4, 200
        )
        self.min_confidence = _confidence_setting()
        self.generation = 0
        self.generation_task: asyncio.Task | None = None
        self.stt_task: asyncio.Task | None = None
        self.persistence_task: asyncio.Task | None = None
        self.persistence: asyncio.Queue[list[dict] | None] = asyncio.Queue(maxsize=64)
        self.closed = False
        self.listening = False
        self.disclosed = False
        self.sequence = 0
        self.played = 0
        self.phrases: deque[tuple[int, str]] = deque()
        self.credit = asyncio.Condition()
        self.control = asyncio.Lock()
        self.segments: deque[str] = deque(maxlen=128)
        self.metrics: dict[str, float | None] = {}
        self.finalized_at: float | None = None
        self.speech_at: float | None = None
        self.processing_at: float | None = None
        self.first_audio_at: float | None = None
        self.partial_at: float | None = None
        self.failure: str | None = None
        self.started_at = time.perf_counter()
        self.last_audio = 0.0
        self.rate_started = time.monotonic()
        self.frame_count = 0

    async def _transition(self, target: EngineState, detail: str) -> None:
        allowed = {
            EngineState.IDLE: {EngineState.LISTENING, EngineState.PROCESSING, EngineState.CLOSED},
            EngineState.LISTENING: {EngineState.USER_SPEAKING, EngineState.PROCESSING, EngineState.AI_SPEAKING, EngineState.CLOSED},
            EngineState.USER_SPEAKING: {EngineState.PROCESSING, EngineState.LISTENING, EngineState.CLOSED},
            EngineState.PROCESSING: {EngineState.AI_SPEAKING, EngineState.USER_SPEAKING, EngineState.LISTENING, EngineState.CLOSED},
            EngineState.AI_SPEAKING: {EngineState.USER_SPEAKING, EngineState.PROCESSING, EngineState.LISTENING, EngineState.CLOSED},
            EngineState.CLOSED: set(),
        }
        if target != self.state and target not in allowed[self.state]:
            raise ProviderError(
                f"Invalid conversation state transition: {self.state.value} to {target.value}."
            )
        self.state = target
        await self.transport.event(
            "engine_state", session_id=self.id, state=target.value, detail=detail
        )

    async def _set_turn_state(self, state: str) -> None:
        mapping = {
            "LISTENING": EngineState.LISTENING,
            "RECEIVING_INTERIM_TRANSCRIPT": EngineState.USER_SPEAKING,
            "WAITING_FOR_NATURAL_PAUSE": EngineState.USER_SPEAKING,
            "PREPARING_RESPONSE": EngineState.PROCESSING,
            "RESPONSE_READY": EngineState.PROCESSING,
            "RECONCILING_FINAL_TRANSCRIPT": EngineState.PROCESSING,
            "SPEAKING": EngineState.AI_SPEAKING,
            "INTERRUPTED": EngineState.LISTENING,
        }
        target = mapping.get(state)
        if target:
            await self._transition(target, state.lower())
        self.turn_state = state
        await self.transport.event("turn_state", state=state)

    async def start(self, disclosure: str) -> None:
        await self._transition(EngineState.PROCESSING, "starting")
        warmup = getattr(self.reasoner, "start_warmup", None)
        if warmup:
            warmup()
        self.persistence_task = asyncio.create_task(self._persist_loop())
        await self.transport.event(
            "ready",
            session_id=self.id,
            input_sample_rate=self.input_sample_rate,
            input_channels=1,
            input_sample_format="pcm_s16le",
            input_frame_samples=self.input_frame_samples,
            output_sample_rate=24000,
            natural_pause_ms=self.natural_pause_ms,
            speech_start_ms=self.speech_start_ms,
        )
        await self.interrupt("disclosure")
        self.generation_task = asyncio.create_task(
            self._disclose(disclosure, self.generation)
        )

    async def _persist_loop(self) -> None:
        while True:
            rows = await self.persistence.get()
            try:
                if rows is None:
                    return
                # Retry idempotent writes in the repository, outside the audio path.
                for attempt in range(3):
                    try:
                        await self.persist(rows)
                        break
                    except Exception:
                        if attempt == 2:
                            self.failure = (
                                "Conversation storage is unavailable. Please reconnect."
                            )
                            emit("realtime.persistence.error", session_id=self.id)
                        else:
                            await asyncio.sleep(0.2 * (attempt + 1))
            finally:
                self.persistence.task_done()

    async def record(self, role: str, text: str, **metadata: Any) -> dict[str, Any]:
        row = {
            "event_id": uuid.uuid4().hex,
            "role": role,
            "content": text,
            "generation": self.generation,
            **metadata,
        }
        self.history.append(row)
        await self.persistence.put([copy.deepcopy(row)])
        return row

    async def _disclose(self, text: str, generation: int) -> None:
        try:
            await self._transition(EngineState.AI_SPEAKING, "disclosure")
            await self._speak(text, generation)
            await self._drain(generation)
            if generation != self.generation:
                return
            self.disclosed = True
            await self._transition(EngineState.LISTENING, "listening")
            self.stt_task = asyncio.create_task(self._listen())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._error(exc)

    async def feed(self, pcm: bytes) -> None:
        if not self.listening or not self.disclosed:
            return
        if len(pcm) != self.input_frame_samples * 2:
            raise ProviderError(
                f"Expected a {self.input_frame_samples}-sample mono PCM16 frame."
            )
        now = time.monotonic()
        if now - self.rate_started > 1:
            self.frame_count = 0
            self.rate_started = now
        self.frame_count += 1
        max_frames_per_second = max(
            60, math.ceil(self.input_sample_rate / self.input_frame_samples * 1.5)
        )
        if self.frame_count > max_frames_per_second:
            raise ProviderError("Audio arrived faster than real time.")
        self.last_audio = now
        if self.first_audio_at is None:
            self.first_audio_at = time.perf_counter()
            self.metrics.setdefault("first_audio_frame_received", self.first_audio_at)
        try:
            self.input.queue.put_nowait(pcm)
        except asyncio.QueueFull as exc:
            raise ProviderError(
                "Audio connection is too slow. Reconnect to avoid delayed speech."
            ) from exc

    async def _listen(self) -> None:
        try:
            async for event in self.stt.events(self.input):
                if self.closed:
                    break
                if event.kind == "connected":
                    self.input.clear()
                    self.listening = True
                    await self._transition(EngineState.LISTENING, "listening")
                    await self._set_turn_state("LISTENING")
                    await self.transport.event("listening")
                elif event.kind == "reconnecting":
                    self.listening = False
                    self.input.clear()
                    await self.interrupt("stt_reconnect")
                    await self.transport.event("reconnecting")
                elif event.kind == "speech_started":
                    self.current_turn_id = event.turn_id
                    await self.speech_started("deepgram_speech_start")
                    await self.transport.event(
                        "speech_started",
                        session_id=self.id,
                        turn_id=event.turn_id or self.current_turn_id,
                        source="deepgram_vad",
                    )
                elif event.kind in {"speech_ended", "turn_finalized"}:
                    await self.transport.event(
                        event.kind,
                        session_id=self.id,
                        turn_id=event.turn_id or self.current_turn_id,
                        source="deepgram_turn_detection",
                        silence_window_ms=self.turn_silence_ms,
                    )
                elif event.kind == "processing":
                    self.processing_at = time.perf_counter()
                elif event.kind == "partial":
                    if self.partial_at is None:
                        self.partial_at = time.perf_counter()
                        self.metrics["first_interim_transcript"] = self.partial_at
                    text = self._with_pending_text(event.text)
                    emit(
                        "realtime.transcript.interim",
                        session_id=self.id,
                        turn_id=event.turn_id or self.current_turn_id,
                        revision=self.transcript_revision,
                        content=text,
                    )
                    await self.transport.event(
                        "partial_transcript",
                        session_id=self.id,
                        turn_id=event.turn_id or self.current_turn_id,
                        revision=self.transcript_revision,
                        text=text,
                    )
                    if (
                        self.early_turn
                        and transcript_key(text) != self.early_turn["key"]
                    ):
                        self.early_turn["invalidated"] = True
                        await self.interrupt("interim_revision_changed")
                    await self.prepare_draft(text)
                elif event.kind == "final":
                    if event.segment_id and event.segment_id in self.segments:
                        continue
                    if event.segment_id:
                        self.segments.append(event.segment_id)
                    text = event.text.strip()
                    if not text or len(text) > 4000:
                        continue
                    self.current_turn_id = event.turn_id or self.current_turn_id
                    await self.begin_turn(text, event.latency_ms)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.listening = False
            await self.interrupt("stt_error")
            await self._error(exc)

    async def _generate(
        self, question: str, generation: int, draft: Draft | None = None
    ) -> None:
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=4)
        context = self._reasoning_context(question)
        segmenter = PhraseSegmenter(
            min_words=int(os.getenv("REALTIME_PHRASE_MIN_WORDS", "5"))
        )

        async def produce() -> None:
            stream = draft.stream() if draft else self.reasoner.stream(context)
            async for token in stream:
                self.metrics.setdefault(
                    "llm_first_token",
                    (
                        draft.first_token_at
                        if draft
                        else getattr(self.reasoner, "first_token_at", None)
                    )
                    or time.perf_counter(),
                )
                for phrase in segmenter.feed(token):
                    if echoes_question(question, phrase):
                        raise ProviderError(
                            "The model repeated the question; speech was stopped."
                        )
                    self.metrics.setdefault("first_phrase_ready", time.perf_counter())
                    emit(
                        "realtime.response.phrase",
                        session_id=self.id,
                        turn_id=self.current_turn_id,
                        generation=generation,
                        content=phrase,
                    )
                    await queue.put(phrase)
            for phrase in segmenter.feed("", final=True):
                if echoes_question(question, phrase):
                    raise ProviderError(
                        "The model repeated the question; speech was stopped."
                    )
                self.metrics.setdefault("first_phrase_ready", time.perf_counter())
                emit(
                    "realtime.response.phrase",
                    session_id=self.id,
                    turn_id=self.current_turn_id,
                    generation=generation,
                    final_phrase=True,
                    content=phrase,
                )
                await queue.put(phrase)
            await queue.put(None)

        async def consume() -> None:
            while (phrase := await queue.get()) is not None:
                await self._speak(phrase, generation)

        try:
            await self._transition(EngineState.PROCESSING, "thinking")
            await self.transport.event("thinking", generation=generation)
            async with asyncio.TaskGroup() as group:
                group.create_task(produce())
                group.create_task(consume())
            await self._drain(generation)
            if generation == self.generation:
                completed_at = time.perf_counter()
                self.metrics["response_completed"] = completed_at
                if draft and draft.completed_at:
                    self.metrics["draft_completed"] = draft.completed_at
                if self.user_turn_started_at:
                    self.metrics["total_response_from_turn_ms"] = (
                        completed_at - self.user_turn_started_at
                    ) * 1000
                if self.finalized_at:
                    self.metrics["total_response_ms"] = (
                        completed_at - self.finalized_at
                    ) * 1000
                    first_token = self.metrics.get("llm_first_token")
                    first_phrase = self.metrics.get("first_phrase_ready")
                    first_tts = self.metrics.get("tts_first_audio")
                    self.metrics["llm_ttft_ms"] = (
                        max(0, first_token - self.finalized_at) * 1000
                        if first_token
                        else None
                    )
                    self.metrics["tts_ttfa_ms"] = (
                        (first_tts - first_phrase) * 1000
                        if first_tts and first_phrase
                        else None
                    )
                emit(
                    "realtime.turn.metrics",
                    session_id=self.id,
                    generation=generation,
                    metrics=self.metrics,
                )
                await self.transport.event(
                    "turn_complete", generation=generation, metrics=self.metrics
                )
                await self._set_turn_state("LISTENING")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Stop already queued audio when a streamed response fails validation.
            if generation == self.generation:
                self.generation += 1
                self.phrases.clear()
                await self.transport.event(
                    "interrupt", generation=self.generation, cause="generation_error"
                )
                await self._error(exc)
        finally:
            if draft:
                await draft.close()
            if generation != self.generation:
                await self.tts.close()

    async def _speak(self, text: str, generation: int) -> None:
        start_sequence = self.sequence
        self.metrics.setdefault("tts_request_started", time.perf_counter())
        async for pcm in self.tts.synthesize(text):
            if generation != self.generation or self.closed:
                return
            self.metrics.setdefault("tts_first_audio", time.perf_counter())
            async with self.credit:
                await asyncio.wait_for(
                    self.credit.wait_for(
                        lambda: self.sequence - self.played < 8
                        or generation != self.generation
                    ),
                    15,
                )
            if generation != self.generation:
                return
            self.sequence += 1
            await self._transition(EngineState.AI_SPEAKING, "speaking")
            await self.transport.audio(generation, self.sequence, pcm)
        if self.sequence > start_sequence and generation == self.generation:
            self.phrases.append((self.sequence, text))
            await self._record_played()

    async def played_audio(self, generation: int, sequence: int) -> None:
        if (
            generation != self.generation
            or sequence != self.played + 1
            or sequence > self.sequence
        ):
            return
        self.played = sequence
        self.metrics.setdefault("playback_acknowledged_at", time.perf_counter())
        await self._record_played()
        async with self.credit:
            self.credit.notify_all()

    async def playback_started(self, generation: int) -> None:
        if generation != self.generation:
            return
        now = time.perf_counter()
        self.metrics.setdefault("first_audio_played", now)
        if self.user_turn_started_at:
            self.metrics.setdefault(
                "time_to_first_audible_from_turn_ms",
                (now - self.user_turn_started_at) * 1000,
            )
        if self.finalized_at:
            self.metrics.setdefault(
                "time_to_first_audible_ms", (now - self.finalized_at) * 1000
            )
        await self._set_turn_state("SPEAKING")

    async def _record_played(self) -> None:
        while self.phrases and self.phrases[0][0] <= self.played:
            sequence, text = self.phrases.popleft()
            emit(
                "realtime.playback.phrase",
                session_id=self.id,
                turn_id=self.current_turn_id,
                generation=self.generation,
                sequence=sequence,
                content=text,
            )
            await self.record("assistant", text, played=True, sequence=sequence)
            await self.transport.event("reply", generation=self.generation, text=text)

    async def _drain(self, generation: int) -> None:
        async with self.credit:
            await asyncio.wait_for(
                self.credit.wait_for(
                    lambda: self.played >= self.sequence
                    or generation != self.generation
                ),
                15,
            )

    async def _error(self, exc: Exception) -> None:
        if isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        message = (
            str(exc)
            if isinstance(exc, ProviderError)
            else "Real-time response failed. Check backend diagnostics and reconnect."
        )
        emit(
            "realtime.error",
            session_id=self.id,
            error_type=type(exc).__name__,
            message=message if isinstance(exc, ProviderError) else None,
        )
        await self.transport.event("error", message=message)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        tasks = (
            self.generation_task,
            self.stt_task,
            self.early_task,
            self.final_task,
        )
        for task in tasks:
            if task:
                task.cancel()
        await self._cancel_draft()
        await asyncio.gather(
            *(task for task in tasks if task),
            return_exceptions=True,
        )
        await asyncio.gather(
            self.stt.close(),
            self.tts.close(),
            self.reasoner.close(),
            return_exceptions=True,
        )
        if self.persistence_task:
            try:
                await asyncio.wait_for(self.persistence.join(), 10)
                await self.persistence.put(None)
                await self.persistence_task
            except TimeoutError:
                self.persistence_task.cancel()
                await asyncio.gather(self.persistence_task, return_exceptions=True)
                emit("realtime.persistence.drain_timeout", session_id=self.id)
        self.state = EngineState.CLOSED
        self.turn_state = EngineState.CLOSED.value
        emit(
            "realtime.session.closed",
            session_id=self.id,
            duration_seconds=time.perf_counter() - self.started_at,
        )


class SessionManager:
    def __init__(self, limit: int = 20):
        self.sessions: dict[str, ConversationEngine] = {}
        self.limit = limit

    def add(self, engine: ConversationEngine) -> None:
        if engine.id in self.sessions:
            raise ProviderError("This session is already connected.")
        if (
            len(self.sessions) >= self.limit
            or sum(s.user_id == engine.user_id for s in self.sessions.values()) >= 2
        ):
            raise ProviderError("The concurrent-session limit has been reached.")
        self.sessions[engine.id] = engine

    async def remove(self, session_id: str) -> None:
        engine = self.sessions.pop(session_id, None)
        if engine:
            await engine.close()

    async def close(self) -> None:
        await asyncio.gather(*(self.remove(key) for key in list(self.sessions)))
