from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class TranscriptEvent:
    kind: str
    text: str = ""
    segment_id: str = ""
    latency_ms: float | None = None
    turn_id: str = ""
    speaker_id: int | None = None


class STT(Protocol):
    def events(self, audio: AsyncIterator[bytes]) -> AsyncIterator[TranscriptEvent]: ...
    async def close(self) -> None: ...


class TTS(Protocol):
    def synthesize(self, text: str) -> AsyncIterator[bytes]: ...
    async def close(self) -> None: ...


class Reasoner(Protocol):
    def stream(self, context: dict[str, Any]) -> AsyncIterator[str]: ...
    async def close(self) -> None: ...


class MediaTransport(Protocol):
    async def event(self, kind: str, **data: Any) -> None: ...
    async def audio(self, generation: int, sequence: int, pcm: bytes) -> None: ...


Persist = Callable[[list[dict[str, Any]]], Awaitable[None]]


class ProviderError(RuntimeError):
    """Safe message suitable for the UI; never embed provider headers or payloads."""
