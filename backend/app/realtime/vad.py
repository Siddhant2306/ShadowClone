"""Provider-backed speech and turn event semantics for real-time sessions."""

import os
import uuid
from dataclasses import dataclass

from .contracts import ProviderError


def silence_window_ms() -> int:
    try:
        value = int(os.getenv("REALTIME_TURN_SILENCE_MS", "900"))
    except ValueError as exc:
        raise ProviderError("REALTIME_TURN_SILENCE_MS must be an integer.") from exc
    if not 400 <= value <= 2500:
        raise ProviderError("REALTIME_TURN_SILENCE_MS must be between 400 and 2500.")
    return value


@dataclass(frozen=True)
class VADEvent:
    type: str
    session_id: str
    turn_id: str
    finalized: bool = False


class TurnDetector:
    """Track provider speech boundaries separately from finalized user turns."""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.turn_id = ""
        self.speaking = False

    def speech_started(self) -> VADEvent:
        if not self.speaking:
            self.turn_id = uuid.uuid4().hex
        self.speaking = True
        return VADEvent("speech_started", self.session_id, self.turn_id)

    def speech_ended(self) -> VADEvent | None:
        if not self.speaking:
            return None
        self.speaking = False
        return VADEvent("speech_ended", self.session_id, self.turn_id)

    def turn_finalized(self) -> VADEvent:
        if not self.turn_id:
            self.turn_id = uuid.uuid4().hex
        event = VADEvent(
            "turn_finalized", self.session_id, self.turn_id, finalized=True
        )
        self.turn_id = ""
        self.speaking = False
        return event
