"""Bounded, cancellable text drafts. Never synthesize or persist speculative speech."""

import asyncio
import re
import time
import unicodedata


def transcript_key(text: str) -> str:
    return " ".join(
        "".join(
            char.lower() if not unicodedata.category(char).startswith("P") else " "
            for char in text
        ).split()
    )


def is_complete_thought(text: str) -> bool:
    """Reject obvious continuations before a pause can commit a speculative turn."""
    normalized = unicodedata.normalize("NFKC", text).strip().casefold()
    words = re.findall(r"[\w\u0900-\u097f]+", normalized)
    if not words or normalized.endswith(("...", "…", ",")):
        return False
    unfinished = {
        "a",
        "an",
        "the",
        "my",
        "your",
        "its",
        "their",
        "this",
        "these",
        "those",
        "and",
        "also",
        "or",
        "but",
        "because",
        "so",
        "then",
        "if",
        "when",
        "while",
        "although",
        "which",
        "that",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "where",
        "why",
        "how",
        "to",
        "of",
        "for",
        "with",
        "about",
        "from",
        "in",
        "on",
        "at",
        "by",
        "into",
        "through",
        "after",
        "before",
        "during",
        "और",
        "लेकिन",
        "क्योंकि",
        "अगर",
        "जब",
        "में",
        "से",
        "का",
        "की",
        "के",
        "पर",
    }
    if words[-1] in unfinished:
        return False
    if tuple(words) in {
        ("can", "you", "tell", "me"),
        ("could", "you", "tell", "me"),
        ("would", "you", "tell", "me"),
        ("can", "you", "explain"),
        ("could", "you", "explain"),
        ("tell", "me", "about"),
    }:
        return False
    return True


class Draft:
    def __init__(self, reasoner, context):
        self.key = transcript_key(context["question"])
        self.revision: int | None = None
        self.started_at = time.perf_counter()
        self.first_token_at = None
        self.tokens: list[str] = []
        self.characters = 0
        self.changed = asyncio.Event()
        self.completed = asyncio.Event()
        self.error: Exception | None = None
        self.confidence: float | None = None
        self.requires_approval: bool | None = None
        self.completed_at: float | None = None
        self.task = asyncio.create_task(self._produce(reasoner, context))

    async def _produce(self, reasoner, context):
        try:
            async for token in reasoner.stream(context):
                self.first_token_at = self.first_token_at or time.perf_counter()
                self.confidence = getattr(reasoner, "confidence", None)
                self.requires_approval = getattr(reasoner, "requires_approval", None)
                self.characters += len(token)
                if self.characters > 24000:
                    raise ValueError("Draft exceeded response limit")
                self.tokens.append(token)
                self.changed.set()
            self.confidence = getattr(reasoner, "confidence", None)
            self.requires_approval = getattr(reasoner, "requires_approval", None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = exc
        finally:
            self.completed_at = time.perf_counter()
            self.completed.set()
            self.changed.set()

    async def wait_complete(self, timeout: float) -> None:
        await asyncio.wait_for(self.completed.wait(), timeout)
        if self.error:
            raise self.error

    async def wait_ready(self, timeout: float) -> None:
        async def ready() -> None:
            while not self.tokens and not self.completed.is_set():
                self.changed.clear()
                if self.tokens or self.completed.is_set():
                    break
                await self.changed.wait()
            if self.error:
                raise self.error

        await asyncio.wait_for(ready(), timeout)

    async def stream(self):
        cursor = 0
        while True:
            while cursor < len(self.tokens):
                token = self.tokens[cursor]
                cursor += 1
                yield token
            if self.error:
                raise self.error
            if self.completed.is_set():
                return
            self.changed.clear()
            if cursor < len(self.tokens) or self.completed.is_set():
                continue
            await self.changed.wait()

    async def close(self):
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
