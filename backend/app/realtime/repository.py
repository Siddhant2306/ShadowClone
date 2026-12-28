"""Short-lived DB transactions; never hold a SQL session across audio waits."""

import hashlib
import secrets
import time
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.database import engine
from app.models import (
    Conversation,
    LoginSession,
    MeetingContext,
    Memory,
    Profile,
    Voice,
)
from .contracts import ProviderError


def load_identity(cid: str, token: str) -> dict | None:
    with Session(engine) as db:
        login = db.get(LoginSession, hashlib.sha256(token.encode()).hexdigest())
        if not login or login.expires <= time.time():
            return None
        row = db.get(Conversation, cid)
        voice = db.get(Voice, login.user_id)
        if (
            not row
            or row.user_id != login.user_id
            or row.channel != "browser_realtime"
            or not voice
        ):
            return None
        profile = db.get(Profile, login.user_id)
        meeting = db.get(MeetingContext, cid)
        data = profile.data if profile else {}
        return {
            "user_id": login.user_id,
            "expires": login.expires,
            "embedding": voice.embedding,
            "context": {
                "owner": {"name": data.get("display_name", "the owner")},
                "profile": data,
                "meeting_context": meeting.content if meeting else "",
                "history": row.transcript[-24:],
                "memories": list(
                    db.scalars(
                        select(Memory.content)
                        .where(Memory.user_id == login.user_id)
                        .limit(200)
                    )
                ),
            },
        }


def claim(cid: str) -> bool:
    with Session(engine) as db:
        result = db.execute(
            update(Conversation)
            .where(Conversation.id == cid, Conversation.status == "listening")
            .values(status="live")
        )
        db.commit()
        return result.rowcount == 1


def finish(cid: str, completed: bool) -> None:
    with Session(engine) as db:
        db.execute(
            update(Conversation)
            .where(Conversation.id == cid, Conversation.status == "live")
            .values(status="completed" if completed else "listening")
        )
        db.commit()


def append_transcript(cid: str, rows: list[dict]) -> None:
    with Session(engine) as db:
        row = db.scalar(
            select(Conversation).where(Conversation.id == cid).with_for_update()
        )
        if not row:
            raise ProviderError("Conversation was deleted.")
        transcript = list(row.transcript)
        positions = {
            entry.get("event_id"): index
            for index, entry in enumerate(transcript)
            if entry.get("event_id")
        }
        for entry in rows:
            event_id = entry.get("event_id")
            if event_id and event_id in positions:
                transcript[positions[event_id]] = entry
            else:
                if event_id:
                    positions[event_id] = len(transcript)
                transcript.append(entry)
        row.transcript = transcript
        db.commit()


def create(db: Session, uid: str, context: str) -> str:
    if not db.get(Voice, uid):
        raise ProviderError("Enroll your voice in Voice identity first.")
    cid = secrets.token_hex(16)
    now = int(time.time())
    db.add(
        Conversation(
            id=cid,
            user_id=uid,
            channel="browser_realtime",
            status="listening",
            started_at=now,
            transcript=[],
        )
    )
    db.add(
        MeetingContext(
            conversation_id=cid,
            user_id=uid,
            content=context,
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    return cid
