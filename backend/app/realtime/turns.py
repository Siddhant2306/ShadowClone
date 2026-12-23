"""Turn lifecycle and speculative transcript handling for realtime conversations."""

import asyncio
import contextlib
import copy
import time
from typing import Any

from app.diagnostics import emit
from .contracts import ProviderError
from .speculation import Draft, is_complete_thought, transcript_key


class ConversationTurnMixin:
    """Keep turn and draft state transitions together for the conversation engine."""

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
            await self.transport.event(
                "speech_ended",
                session_id=self.id,
                turn_id=self.current_turn_id,
                source="local_vad_pause",
                finalized=False,
            )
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
        if cause == "disclosure":
            # Startup clears stale playback generations before the disclosure,
            # but must remain PROCESSING so disclosure can transition to speaking.
            self.turn_state = "INTERRUPTED"
            await self.transport.event("turn_state", state="INTERRUPTED")
        else:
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
                await self.transport.event(
                    "partial_transcript",
                    session_id=self.id,
                    turn_id=self.current_turn_id,
                    revision=self.transcript_revision,
                    text=text,
                )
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
        emit(
            "realtime.transcript.final",
            session_id=self.id,
            turn_id=self.current_turn_id,
            stt_latency_ms=stt_latency_ms,
            content=text,
        )
        await self.record("user", text)
        await self.transport.event(
            "transcript",
            session_id=self.id,
            turn_id=self.current_turn_id,
            text=text,
            generation=self.generation,
        )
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
        emit(
            "realtime.transcript.final",
            session_id=self.id,
            turn_id=self.current_turn_id,
            reconciled=True,
            content=text,
        )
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
            session_id=self.id,
            turn_id=self.current_turn_id,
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

