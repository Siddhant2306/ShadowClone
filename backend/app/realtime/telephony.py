"""Provider-neutral telephone admission boundary for a future SIP/media gateway.

No public webhook is exposed until provider signature verification is configured.
A gateway must decode its codec into PCM16, verify the inbound call, map the called
number to an authorized owner, and acknowledge actual playout using the engine API.
"""

from .deepgram import DeepgramSTT

from dataclasses import dataclass
from collections.abc import Awaitable, Callable

from .contracts import MediaTransport, Persist, ProviderError, Reasoner
from .engine import ConversationEngine, SessionManager
from .providers import GnaniTTS


@dataclass(frozen=True)
class AuthorizedCall:
    call_id: str
    user_id: str
    caller_id: str
    context: dict
    voice_embedding: dict
    disclosure: str


class TelephoneAdapter:
    def __init__(
        self,
        manager: SessionManager,
        authorize: (
            Callable[[bytes, dict[str, str]], Awaitable[AuthorizedCall]] | None
        ) = None,
    ):
        self.manager = manager
        self.authorize = authorize

    async def admit(
        self,
        signed_payload: bytes,
        headers: dict[str, str],
        media: MediaTransport,
        reasoner: Reasoner,
        persist: Persist,
    ) -> ConversationEngine:
        if self.authorize is None:
            raise ProviderError(
                "Telephone provider signature verification and owner routing are not configured."
            )
        call = await self.authorize(signed_payload, headers)
        if (
            not call.call_id
            or not call.user_id
            or not call.voice_embedding
            or not call.disclosure
        ):
            raise ProviderError(
                "Telephone call lacks authorized owner, voice or disclosure."
            )
        engine = ConversationEngine(
            "call-" + call.call_id,
            call.user_id,
            "telephone_realtime",
            call.context,
            DeepgramSTT(call.call_id, sample_rate=8000),
            reasoner,
            GnaniTTS(call.voice_embedding),
            media,
            persist,
        )
        try:
            self.manager.add(engine)
            await engine.start(call.disclosure)
        except BaseException:
            if self.manager.sessions.get(engine.id) is engine:
                await self.manager.remove(engine.id)
            else:
                await engine.close()
            raise
        return engine

    async def disconnected(self, call_id: str) -> None:
        await self.manager.remove("call-" + call_id)
