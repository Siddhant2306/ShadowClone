"""Incremental speech from the same hard prompt, context and Reply contract.

Approval metadata MUST precede response_text. Fail closed if the provider changes
field order: private reasoning/JSON is never forwarded to the speech engine.
"""

import json
import os
import re
import uuid
import time
import asyncio
from collections.abc import AsyncIterator

import httpx

from app.diagnostics import emit
from app.reasoning import Reply, participant_prompt, system_prompt
from app.services.reply_quality import echoes_question, normalized_words
from .contracts import ProviderError


class SpeechJSON:
    def __init__(self):
        self.buffer = ""
        self.cursor = 1
        self.metadata: dict = {}
        self.string_start: int | None = None
        self.string_end: int | None = None
        self.emitted = ""

    def feed(self, fragment: str) -> str:
        self.buffer += fragment
        if self.cursor == 1 and not self.metadata and self.string_start is None:
            self.buffer = self.buffer.lstrip()
        if len(self.buffer) > 24000:
            raise ProviderError("Model output exceeded the streaming limit.")
        decoder = json.JSONDecoder()
        if not self.buffer.startswith("{"):
            if self.buffer.strip():
                raise ProviderError("Model returned an invalid JSON prefix.")
            self.buffer = ""
            return ""
        while self.string_start is None:
            pos = self.cursor
            while pos < len(self.buffer) and self.buffer[pos] in " \r\n\t,":
                pos += 1
            try:
                key, end = decoder.raw_decode(self.buffer, pos)
            except ValueError:
                return ""
            if not isinstance(key, str):
                raise ProviderError("Invalid response field.")
            pos = end
            while pos < len(self.buffer) and self.buffer[pos].isspace():
                pos += 1
            if pos >= len(self.buffer):
                return ""
            if self.buffer[pos] != ":":
                raise ProviderError("Invalid response field separator.")
            pos += 1
            while pos < len(self.buffer) and self.buffer[pos].isspace():
                pos += 1
            if pos >= len(self.buffer):
                return ""
            if key == "response_text":
                if set(self.metadata) != {"requires_approval", "confidence", "reason"}:
                    raise ProviderError(
                        "Model must return approval metadata before speech."
                    )
                if type(self.metadata["requires_approval"]) is not bool:
                    raise ProviderError("Invalid approval value.")
                Reply.model_validate({**self.metadata, "response_text": "validation"})
                if self.buffer[pos] != '"':
                    raise ProviderError("Invalid speech field.")
                self.string_start = pos
                self.cursor = pos + 1
                break
            if (
                key not in {"requires_approval", "confidence", "reason"}
                or key in self.metadata
            ):
                raise ProviderError("Unexpected or duplicate response field.")
            try:
                value, end = decoder.raw_decode(self.buffer, pos)
            except ValueError:
                return ""
            # A number may still be arriving (e.g. 0 followed by .95).
            if end == len(self.buffer) or not self.buffer[end:].lstrip().startswith(
                ","
            ):
                return ""
            self.metadata[key] = value
            self.cursor = end
        pos = self.cursor
        while pos < len(self.buffer) and self.string_end is None:
            if self.buffer[pos] == '"':
                self.string_end = pos
                break
            if self.buffer[pos] == "\\":
                size = 6 if self.buffer[pos + 1 : pos + 2] == "u" else 2
                if pos + size > len(self.buffer):
                    break
                pos += size
            else:
                pos += 1
        self.cursor = pos
        decoded = json.loads(self.buffer[self.string_start : pos] + '"')
        if decoded and 0xD800 <= ord(decoded[-1]) <= 0xDBFF:
            decoded = decoded[:-1]
        delta = decoded[len(self.emitted) :]
        self.emitted = decoded
        return delta

    def finish(self) -> Reply:
        if self.string_end is None or self.buffer[self.string_end + 1 :].strip() != "}":
            raise ProviderError("Incomplete or reordered response JSON.")
        return Reply.model_validate_json(self.buffer)


class StreamingReasoner:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5))
        self.first_token_at: float | None = None
        self.warmup_task: asyncio.Task | None = None
        self.confidence: float | None = None
        self.requires_approval: bool | None = None

    def start_warmup(self) -> None:
        if self.warmup_task is None:
            self.warmup_task = asyncio.create_task(self._warmup())

    async def _warmup(self) -> None:
        """Load the local model while disclosure plays, without generating an answer."""
        started = time.perf_counter()
        try:
            response = await self.client.post(
                os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
                + "/api/generate",
                json={
                    "model": os.getenv("LLM_MODEL", "qwen3:4b"),
                    "stream": False,
                    "keep_alive": "30m",
                },
            )
            response.raise_for_status()
            emit(
                "realtime.model.warmed",
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )
        except httpx.HTTPError as exc:
            emit("realtime.model.warmup_failed", error_type=type(exc).__name__)

    async def stream(self, context: dict) -> AsyncIterator[str]:
        if self.warmup_task:
            await asyncio.shield(self.warmup_task)
        if os.getenv("LLM_PROVIDER", "ollama") != "ollama":
            raise ProviderError(
                "The real-time path currently requires LLM_PROVIDER=ollama."
            )
        schema = Reply.model_json_schema()
        order = ["requires_approval", "confidence", "reason", "response_text"]
        schema["properties"] = {key: schema["properties"][key] for key in order}
        schema["required"] = order
        schema["additionalProperties"] = False
        prompt = system_prompt() + (
            "\nREAL-TIME OUTPUT ORDER: Emit exactly these fields in this order: "
            "requires_approval, confidence, reason, response_text. Keep reason under "
            "eight words. response_text MUST be the last field. Emit the actual answer, "
            "not a copy of the participant's question. All other instructions still apply."
        )
        payload = {
            "model": os.getenv("LLM_MODEL", "qwen3:4b"),
            "stream": True,
            "think": False,
            "format": schema,
            "options": {"temperature": 0, "num_predict": 1000},
            "keep_alive": "30m",
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": participant_prompt(context)},
            ],
        }
        call_id = uuid.uuid4().hex
        emit(
            "ai.request",
            call_id=call_id,
            provider="ollama",
            realtime=True,
            content=payload,
        )
        parser = SpeechJSON()
        completed = False
        self.first_token_at = None
        self.confidence = None
        self.requires_approval = None
        held = ""
        released = False
        question_words = " ".join(normalized_words(context.get("question", "")))
        try:
            async with self.client.stream(
                "POST",
                os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
                + "/api/chat",
                json=payload,
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    event = json.loads(line)
                    if "error" in event:
                        raise ProviderError("Ollama reported a generation error.")
                    fragment = event.get("message", {}).get("content", "")
                    if fragment:
                        if self.first_token_at is None:
                            self.first_token_at = time.perf_counter()
                        delta = parser.feed(fragment)
                        if "confidence" in parser.metadata:
                            self.confidence = parser.metadata["confidence"]
                        if "requires_approval" in parser.metadata:
                            self.requires_approval = parser.metadata[
                                "requires_approval"
                            ]
                        if parser.metadata.get("requires_approval") is True:
                            # Only a fixed safe deferral is spoken; no proposed commitment.
                            yield (
                                "इसके लिए मालिक की पुष्टि चाहिए।"
                                if re.search(
                                    r"[\u0900-\u097f]", context.get("question", "")
                                )
                                else "I need the owner's confirmation before agreeing to that."
                            )
                            emit("ai.approval.deferred", call_id=call_id)
                            return
                        if delta:
                            if released:
                                yield delta
                            else:
                                held += delta
                                normalized = " ".join(normalized_words(held))
                                # Hold a copied question prefix before phrase splitting can
                                # accidentally turn it into multiple apparently valid replies.
                                if (
                                    normalized
                                    and not question_words.startswith(normalized)
                                    and not normalized.startswith(question_words)
                                ):
                                    released = True
                                    yield held
                                    held = ""
                    if event.get("done") is True:
                        completed = True
                        emit(
                            "ai.usage",
                            call_id=call_id,
                            provider="ollama",
                            prompt_tokens=event.get("prompt_eval_count"),
                            completion_tokens=event.get("eval_count"),
                        )
                        break
            if not completed:
                raise ProviderError("Ollama stream ended before completion.")
            reply = parser.finish()
            if echoes_question(context.get("question", ""), reply.response_text):
                raise ProviderError(
                    "The model repeated the question. Please try again."
                )
            if held:
                yield held
            emit("ai.complete", call_id=call_id, content=reply.model_dump())
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            raise ProviderError(
                "Reasoning failed or returned invalid streaming output."
            ) from exc

    async def close(self) -> None:
        if self.warmup_task and not self.warmup_task.done():
            self.warmup_task.cancel()
            await asyncio.gather(self.warmup_task, return_exceptions=True)
        await self.client.aclose()
