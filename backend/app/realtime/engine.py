"""One isolated conversation engine for browser and authorized telephone media."""

import asyncio
import contextlib
import copy
import os
import time
import uuid
from collections import deque
from typing import Any

from app.diagnostics import emit
from app.services.reply_quality import echoes_question
from .contracts import MediaTransport, Persist, ProviderError, Reasoner, STT, TTS
from .phrases import PhraseSegmenter
from .speculation import Draft, is_complete_thought, transcript_key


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


class ConversationEngine:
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
    ):
        self.id, self.user_id, self.mode = session_id, user_id, mode
        self.context = copy.deepcopy(context)
        self.history: deque[dict] = deque(
            self.context.pop("history", [])[-24:], maxlen=24
        )
        self.stt, self.reasoner, self.tts = stt, reasoner, tts
        self.transport, self.persist = transport, persist
        self.input = PCMInput()
        self.draft: Draft | None = None
        self.draft_timer: asyncio.Task | None = None
        self.partial_text = ""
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
        self.turn_state = "LISTENING"
        self.stability_ms = _integer_setting(
            "REALTIME_STABILITY_MS", 250, 100, 1500
        )
        self.natural_pause_ms = _integer_setting(
            "REALTIME_NATURAL_PAUSE_MS", 350, 150, 1500
        )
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

    async def start(self, disclosure: str) -> None:
        warmup = getattr(self.reasoner, "start_warmup", None)
        if warmup:
            warmup()
        self.persistence_task = asyncio.create_task(self._persist_loop())
        await self.transport.event(
            "ready",
            session_id=self.id,
            input_sample_rate=16000,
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
            await self._speak(text, generation)
            await self._drain(generation)
            if generation != self.generation:
                return
            self.disclosed = True
            self.stt_task = asyncio.create_task(self._listen())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._error(exc)

    async def feed(self, pcm: bytes) -> None:
        if not self.listening or not self.disclosed:
            return
        if len(pcm) != 1024:
            raise ProviderError("Expected a 1024-byte mono PCM frame.")
        now = time.monotonic()
        if now - self.rate_started > 1:
            self.frame_count = 0
            self.rate_started = now
        self.frame_count += 1
        if self.frame_count > 60:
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
                    await self._set_turn_state("LISTENING")
                    await self.transport.event("listening")
                elif event.kind == "reconnecting":
                    self.listening = False
                    self.input.clear()
                    await self.interrupt("stt_reconnect")
                    await self.transport.event("reconnecting")
                elif event.kind == "speech_start":
                    await self.speech_started("deepgram_speech_start")
                elif event.kind == "processing":
                    self.processing_at = time.perf_counter()
                elif event.kind == "partial":
                    if self.partial_at is None:
                        self.partial_at = time.perf_counter()
                        self.metrics["first_interim_transcript"] = self.partial_at
                    text = self._with_pending_text(event.text)
                    await self.transport.event("partial_transcript", text=text)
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
                    await self.begin_turn(text, event.latency_ms)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.listening = False
            await self.interrupt("stt_error")
            await self._error(exc)

    async def _set_turn_state(self, state: str) -> None:
        self.turn_state = state
        await self.transport.event("turn_state", state=state)

    async def speech_started(self, cause: str = "participant") -> None:
        async with self.control:
            if self.speech_active:
                return
            now = time.perf_counter()
            self.speech_active = True
            self.pause_started_at = None
            continuing = bool(self.pending_incomplete_text)
            self.user_turn_started_at = (
                self.pending_started_at or self.user_turn_started_at or now
                if continuing
                else self.first_audio_at or now
            )
            self.speech_at = (
                self.pending_started_at or self.speech_at or now
                if continuing
                else now
            )
            interrupted_early = bool(self.early_turn)
            if self.early_turn:
                self.early_turn["interrupted"] = True
            if not continuing:
                self.turn_revision_count = 0
                self.metrics = {
                    "audio_input_started": now,
                    "first_audio_received": self.first_audio_at,
                    "transcript_revision_count": 0,
                }
            self.finalized_at = None
            if interrupted_early:
                self.metrics["interruption_detected"] = now
            await self._interrupt(cause)
            await self._set_turn_state("RECEIVING_INTERIM_TRANSCRIPT")

    async def speech_paused(self) -> None:
        async with self.control:
            if not self.speech_active or not self.partial_text:
                return
            self.speech_active = False
            self.pause_started_at = time.perf_counter()
            self.metrics["natural_pause_detected"] = self.pause_started_at
            self.early_task = asyncio.create_task(
                self._try_early_commit(self.transcript_revision)
            )
            await self._set_turn_state("WAITING_FOR_NATURAL_PAUSE")

    async def _try_early_commit(self, revision: int) -> None:
        current = asyncio.current_task()
        try:
            changed_at = self.transcript_changed_at
            if changed_at is None:
                return
            stable_for = (time.perf_counter() - changed_at) * 1000
            if stable_for < self.stability_ms:
                await asyncio.sleep((self.stability_ms - stable_for) / 1000)
            if self.final_wait_ms:
                await asyncio.sleep(self.final_wait_ms / 1000)

            async with self.control:
                if (
                    self.closed
                    or self.speech_active
                    or self.transcript_revision != revision
                    or not is_complete_thought(self.partial_text)
                ):
                    return
                draft = self.draft
                if (
                    not draft
                    or draft.key != transcript_key(self.partial_text)
                    or draft.revision != revision
                ):
                    return
                self.metrics["transcript_stability_ms"] = (
                    time.perf_counter()
                    - (self.transcript_changed_at or time.perf_counter())
                ) * 1000
                await self._set_turn_state("PREPARING_RESPONSE")

            draft_age = (time.perf_counter() - draft.started_at) * 1000
            remaining_ms = self.max_draft_ms - draft_age
            if remaining_ms <= 0:
                return
            await draft.wait_ready(remaining_ms / 1000)
            if (
                draft.confidence is None
                or draft.confidence < self.min_confidence
                or draft.requires_approval is not False
            ):
                self.metrics["early_commit_rejected"] = (
                    self.metrics.get("early_commit_rejected", 0) or 0
                ) + 1
                self.metrics["early_commit_rejected_confidence"] = 1
                await self._set_turn_state("LISTENING")
                return

            async with self.control:
                if (
                    self.closed
                    or self.speech_active
                    or self.transcript_revision != revision
                    or self.draft is not draft
                    or not is_complete_thought(self.partial_text)
                ):
                    return
                question = self.partial_text
                now = time.perf_counter()
                self.metrics["draft_first_token"] = draft.first_token_at or now
                self.metrics["early_response_committed"] = now
                self.metrics["early_commit"] = 1
                self.metrics["draft_confidence"] = draft.confidence
                await self._set_turn_state("RESPONSE_READY")
                self.draft = None
                self.early_task = None
                await self._interrupt("early_commit")
                generation = self.generation
                self.finalized_at = None
                self.early_turn = {
                    "key": transcript_key(question),
                    "text": question,
                    "revision": revision,
                    "generation": generation,
                    "row": await self.record(
                        "user", question, early=True, revision=revision
                    ),
                    "invalidated": False,
                    "interrupted": False,
                    "metrics": self.metrics,
                    "started_at": self.user_turn_started_at,
                }
                self.first_audio_at = None
                self.final_task = asyncio.create_task(
                    self._wait_for_final_transcript(revision)
                )
                self.metrics["draft_reused"] = 1
                emit(
                    "realtime.draft.reused",
                    session_id=self.id,
                    revision=revision,
                    early=True,
                )
                await self.transport.event(
                    "early_committed",
                    text=question,
                    revision=revision,
                    generation=generation,
                )
                await self._set_turn_state("PREPARING_RESPONSE")
                self.generation_task = asyncio.create_task(
                    self._generate(question, generation, draft)
                )
                emit(
                    "realtime.early_commit",
                    session_id=self.id,
                    revision=revision,
                    confidence=draft.confidence,
                )
        except asyncio.TimeoutError:
            self.metrics["early_commit_not_ready"] = (
                self.metrics.get("early_commit_not_ready", 0) or 0
            ) + 1
            await self._set_turn_state("LISTENING")
            emit("realtime.draft.not_ready", session_id=self.id, revision=revision)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            emit(
                "realtime.early_commit.error",
                session_id=self.id,
                error_type=type(exc).__name__,
            )
        finally:
            if self.early_task is current:
                self.early_task = None

    async def _wait_for_final_transcript(self, revision: int) -> None:
        try:
            await asyncio.sleep(self.final_timeout_ms / 1000)
            if self.early_turn and self.early_turn["revision"] == revision:
                turn_metrics = self.early_turn["metrics"]
                turn_metrics["final_transcript_timeout"] = 1
                row = self.early_turn["row"]
                row["final_transcript_timeout"] = True
                await self.persistence.put([copy.deepcopy(row)])
                emit(
                    "realtime.final_transcript.timeout",
                    session_id=self.id,
                    revision=revision,
                )
                await self.transport.event(
                    "transcript_reconciliation_timeout",
                    revision=revision,
                    metrics=turn_metrics,
                )
        except asyncio.CancelledError:
            raise
        finally:
            if self.final_task is asyncio.current_task():
                self.final_task = None

    async def interrupt(self, cause: str = "participant") -> None:
        async with self.control:
            await self._interrupt(cause)
            if cause == "participant":
                await self._set_turn_state("LISTENING")

    async def _interrupt(self, cause: str) -> None:
        early = self.early_task
        self.early_task = None
        if early and early is not asyncio.current_task() and not early.done():
            early.cancel()
            await asyncio.gather(early, return_exceptions=True)
        await self._cancel_draft()
        old = self.generation_task
        self.generation_task = None
        self.generation += 1
        self.sequence = self.played = 0
        self.phrases.clear()
        if old and not old.done():
            old.cancel()
        await self.transport.event("interrupt", generation=self.generation, cause=cause)
        async with self.credit:
            self.credit.notify_all()
        await self._set_turn_state("INTERRUPTED")
        if old and old is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError):
                await old
        emit(
            "realtime.interrupt",
            session_id=self.id,
            generation=self.generation,
            cause=cause,
        )

    async def begin_turn(self, text: str, stt_latency_ms: float | None = None) -> None:
        async with self.control:
            text = self._with_pending_text(text)
            if not is_complete_thought(text):
                if not self.pending_incomplete_text:
                    self.pending_started_at = (
                        self.user_turn_started_at or self.speech_at
                    )
                self.pending_incomplete_text = text
                self.speech_active = False
                await self._interrupt("incomplete_utterance")
                await self._set_turn_state("LISTENING")
                await self.transport.event("partial_transcript", text=text)
                emit(
                    "realtime.turn.incomplete",
                    session_id=self.id,
                    revision=self.transcript_revision,
                )
                return
            pending_started_at = self.pending_started_at
            self.pending_incomplete_text = ""
            self.pending_started_at = None
            if pending_started_at:
                self.user_turn_started_at = pending_started_at
                self.speech_at = pending_started_at
            await self._begin_turn(text, stt_latency_ms)

    def _with_pending_text(self, text: str) -> str:
        pending = self.pending_incomplete_text.strip()
        text = text.strip()
        if not pending or transcript_key(text).startswith(transcript_key(pending)):
            return text
        return f"{pending} {text}".strip()

    async def _begin_turn(self, text: str, stt_latency_ms: float | None) -> None:
        if self.early_turn:
            await self._reconcile_early_turn(text, stt_latency_ms)
            return
        draft = self.draft
        if draft and draft.key == transcript_key(text):
            self.draft = None
        else:
            draft = None
        await self._interrupt("new_turn")
        self.speech_active = False
        self.finalized_at = time.perf_counter()
        self.metrics.update({
            "audio_input_started": self.pending_started_at or self.speech_at,
            "first_audio_received": self.first_audio_at,
            "first_partial_transcript": self.partial_at,
            "final_transcript_received": self.finalized_at,
            "turn_finalized": self.finalized_at,
            "transcript_revision_count": self.turn_revision_count,
            "stt_latency_ms": stt_latency_ms,
            "time_to_first_interim_ms": (
                (self.partial_at - (self.pending_started_at or self.speech_at)) * 1000
                if self.partial_at and (self.pending_started_at or self.speech_at)
                else None
            ),
            "end_of_turn_delay_ms": (
                (self.finalized_at - self.processing_at) * 1000
                if self.processing_at
                else None
            ),
            "finalization_wait_ms": (
                (self.finalized_at - (self.pending_started_at or self.user_turn_started_at)) * 1000
                if self.pending_started_at or self.user_turn_started_at
                else None
            ),
        })
        self.partial_at = self.processing_at = self.speech_at = self.first_audio_at = (
            None
        )
        if draft:
            self.metrics["draft_started"] = draft.started_at
            self.metrics["draft_reused"] = 1
            emit(
                "realtime.draft.reused",
                session_id=self.id,
                revision=draft.revision,
                early=False,
            )
        await self.record("user", text)
        await self.transport.event("transcript", text=text, generation=self.generation)
        await self._set_turn_state("RECONCILING_FINAL_TRANSCRIPT")
        self.generation_task = asyncio.create_task(
            self._generate(text, self.generation, draft)
        )

    async def _reconcile_early_turn(
        self, text: str, stt_latency_ms: float | None
    ) -> None:
        early = self.early_turn
        if not early:
            return
        final_task = self.final_task
        self.final_task = None
        if final_task and final_task is not asyncio.current_task() and not final_task.done():
            final_task.cancel()
            await asyncio.gather(final_task, return_exceptions=True)
        now = time.perf_counter()
        key = transcript_key(text)
        matches = key == early["key"] and not early["invalidated"]
        row = early["row"]
        row.update(
            content=text,
            early=False,
            reconciled=True,
            stt_latency_ms=stt_latency_ms,
        )
        await self.persistence.put([copy.deepcopy(row)])
        turn_metrics = early["metrics"]
        if not early["interrupted"]:
            self.finalized_at = now
            self.speech_active = False
        turn_metrics.update(
            final_transcript_received=now,
            turn_finalized=now,
            stt_latency_ms=stt_latency_ms,
            finalization_wait_ms=(
                (now - early["started_at"]) * 1000
                if early["started_at"]
                else None
            ),
            transcript_reconciled=1 if matches else 0,
            transcript_revision_count=self.turn_revision_count,
        )
        if turn_metrics.get("first_audio_played"):
            first_played = turn_metrics["first_audio_played"]
            turn_metrics["time_to_first_audible_ms"] = max(
                0, (first_played - now) * 1000
            )
            if first_played < now:
                turn_metrics["audible_before_final_transcript"] = 1
        await self.transport.event(
            "transcript",
            text=text,
            generation=self.generation,
        )
        self.early_turn = None
        if self.finalized_at is not None:
            self.metrics = turn_metrics
        if matches or early["interrupted"]:
            emit("realtime.early_commit.reconciled", session_id=self.id)
            if (
                not early["interrupted"]
                and self.generation_task
                and self.generation_task.done()
            ):
                emit(
                    "realtime.turn.metrics",
                    session_id=self.id,
                    generation=self.generation,
                    metrics=turn_metrics,
                )
                await self.transport.event("turn_metrics", metrics=turn_metrics)
            return

        if early["interrupted"]:
            return
        draft = self.draft
        if draft and draft.key == key:
            self.draft = None
        else:
            draft = None
        turn_metrics["early_transcript_mismatch"] = 1
        self.metrics = turn_metrics
        await self._interrupt("final_transcript_mismatch")
        await self._set_turn_state("RECONCILING_FINAL_TRANSCRIPT")
        self.generation_task = asyncio.create_task(
            self._generate(text, self.generation, draft)
        )

    def _reasoning_context(self, question: str) -> dict:
        context = copy.deepcopy(self.context)
        terms = set(question.lower().split())
        context["memories"] = [
            m for m in context.get("memories", []) if terms & set(m.lower().split())
        ][:5]
        history = list(self.history)
        if (
            history
            and history[-1]["role"] == "user"
            and history[-1]["content"] == question
        ):
            history.pop()
        context.update(question=question, history=history[-24:], channel=self.mode)
        return context

    async def _cancel_draft(self) -> None:
        if self.draft_timer:
            self.draft_timer.cancel()
            await asyncio.gather(self.draft_timer, return_exceptions=True)
            self.draft_timer = None
        if self.draft:
            revision = self.draft.revision
            self.metrics["draft_discarded"] = (
                self.metrics.get("draft_discarded", 0) or 0
            ) + 1
            await self.draft.close()
            emit(
                "realtime.draft.cancelled",
                session_id=self.id,
                revision=revision,
            )
            self.draft = None
        self.partial_text = ""
        self.transcript_changed_at = None

    async def prepare_draft(self, text: str) -> None:
        async with self.control:
            key = transcript_key(text)
            if key == transcript_key(self.partial_text):
                return
            early = self.early_task
            self.early_task = None
            if early and early is not asyncio.current_task() and not early.done():
                early.cancel()
                await asyncio.gather(early, return_exceptions=True)
            await self._cancel_draft()
            self.partial_text = text
            self.transcript_revision += 1
            self.turn_revision_count += 1
            revision = self.transcript_revision
            self.transcript_changed_at = time.perf_counter()
            self.metrics["transcript_revision_count"] = self.turn_revision_count
            if len(key) < self.min_draft_chars or len(text) > 4000:
                return

            async def prepare():
                try:
                    await asyncio.sleep(self.stability_ms / 1000)
                    if self.closed or self.transcript_revision != revision:
                        return
                    if transcript_key(self.partial_text) != key:
                        return
                    self.draft = Draft(self.reasoner, self._reasoning_context(text))
                    self.draft.revision = revision
                    self.metrics["draft_started"] = self.draft.started_at
                    emit(
                        "realtime.draft.started",
                        session_id=self.id,
                        revision=revision,
                    )
                    await self.transport.event("drafting")
                finally:
                    self.draft_timer = None

            self.draft_timer = asyncio.create_task(prepare())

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
                    await queue.put(phrase)
            for phrase in segmenter.feed("", final=True):
                if echoes_question(question, phrase):
                    raise ProviderError(
                        "The model repeated the question; speech was stopped."
                    )
                self.metrics.setdefault("first_phrase_ready", time.perf_counter())
                await queue.put(phrase)
            await queue.put(None)

        async def consume() -> None:
            while (phrase := await queue.get()) is not None:
                await self._speak(phrase, generation)

        try:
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
                self.turn_state = "LISTENING"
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
        emit("realtime.error", session_id=self.id, error_type=type(exc).__name__)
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
