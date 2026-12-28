"""Browser WebSocket session using a real SQLite repository and fake providers."""

import asyncio
import hashlib
import struct
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.main import app
from app.database import Base, database
from app.models import User, LoginSession, Voice, Conversation
from app.realtime import repository
from app.realtime.contracts import TranscriptEvent
from app.routes import realtime
from test_realtime import FakeTTS, FakeReasoner


@pytest.fixture
def browser(monkeypatch):
    db_engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(db_engine)
    with Session(db_engine) as db:
        db.add(User(id="owner", email="realtime@example.com", password_hash="not-used"))
        db.add(
            LoginSession(
                token_hash=hashlib.sha256(b"cookie-for-test").hexdigest(),
                user_id="owner",
                expires=int(time.time()) + 1000,
            )
        )
        db.add(Voice(user_id="owner", embedding={"embedding": "private"}, consent_at=1))
        db.commit()

    def session():
        with Session(db_engine) as db:
            yield db

    class STT:
        async def events(self, audio):
            yield TranscriptEvent("connected")
            async for frame in audio:
                yield TranscriptEvent("final", "What is the plan?", "one")

        async def close(self):
            pass

    monkeypatch.setenv("REALTIME_ENABLED", "true")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-key")
    monkeypatch.setenv("GNANI_API_KEY", "test-only")
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setattr(repository, "engine", db_engine)
    monkeypatch.setattr(realtime, "DeepgramSTT", lambda *args: STT())
    monkeypatch.setattr(realtime, "GnaniTTS", lambda *args: FakeTTS())
    monkeypatch.setattr(realtime, "StreamingReasoner", FakeReasoner)
    previous = app.dependency_overrides.get(database)
    app.dependency_overrides[database] = session
    try:
        with TestClient(app, headers={"origin": "http://localhost:5173"}) as client:
            client.cookies.set("shadow_session", "cookie-for-test")
            yield client, db_engine
    finally:
        if previous:
            app.dependency_overrides[database] = previous
        else:
            app.dependency_overrides.pop(database, None)
        db_engine.dispose()


def receive_until(socket, target):
    seen = []
    for _ in range(50):
        message = socket.receive()
        if message.get("bytes"):
            generation, sequence = struct.unpack("!II", message["bytes"][:8])
            socket.send_json(
                {"type": "played", "generation": generation, "sequence": sequence}
            )
        elif message.get("text"):
            import json

            event = json.loads(message["text"])
            assert event["type"] != "error", event
            seen.append(event)
            if event["type"] == target:
                return seen
    pytest.fail(f"Did not receive {target}")


def test_authenticated_browser_pipeline_and_persistence(browser):
    client, db_engine = browser
    response = client.post(
        "/api/realtime/sessions",
        json={"participants_consented": True, "context": "Discuss our plans"},
    )
    assert response.status_code == 200
    cid = response.json()["id"]
    with client.websocket_connect(f"/api/realtime/sessions/{cid}/media") as socket:
        receive_until(socket, "listening")
        socket.send_bytes(b"\0\0" * 512)
        events = receive_until(socket, "turn_complete")
        assert any(event["type"] == "transcript" for event in events)
        assert any(event["type"] == "reply" for event in events)
        socket.send_json({"type": "stop"})
        assert socket.receive()["type"] == "websocket.close"
    with Session(db_engine) as db:
        row = db.get(Conversation, cid)
        assert row.status == "completed"
        assert any(entry["role"] == "user" for entry in row.transcript)
        assert all(
            entry.get("played")
            for entry in row.transcript
            if entry["role"] == "assistant"
        )
    assert not app.state.realtime_sessions.sessions


def test_consent_and_cookie_required(browser):
    client, _ = browser
    assert client.post("/api/realtime/sessions", json={}).status_code == 422
    client.cookies.clear()
    assert (
        client.post(
            "/api/realtime/sessions", json={"participants_consented": True}
        ).status_code
        == 401
    )
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/realtime/sessions/missing/media"):
            pass


def test_wrong_owner_and_origin_cannot_open_media(browser):
    client, db_engine = browser
    cid = client.post(
        "/api/realtime/sessions", json={"participants_consented": True}
    ).json()["id"]
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            f"/api/realtime/sessions/{cid}/media",
            headers={"origin": "https://untrusted.example"},
        ):
            pass
    with Session(db_engine) as db:
        db.add(User(id="other", email="other@example.com", password_hash="unused"))
        db.add(
            LoginSession(
                token_hash=hashlib.sha256(b"other-cookie").hexdigest(),
                user_id="other",
                expires=int(time.time()) + 1000,
            )
        )
        db.commit()
    client.cookies.set("shadow_session", "other-cookie")
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/api/realtime/sessions/{cid}/media"):
            pass


def test_feature_flag_preserves_old_api(browser, monkeypatch):
    client, _ = browser
    monkeypatch.setenv("REALTIME_ENABLED", "false")
    assert (
        client.post(
            "/api/realtime/sessions", json={"participants_consented": True}
        ).status_code
        == 503
    )
    assert client.get("/api/me").status_code == 200


def test_transcript_reconciliation_updates_the_same_user_event(browser):
    client, db_engine = browser
    cid = client.post(
        "/api/realtime/sessions",
        json={"participants_consented": True},
    ).json()["id"]
    initial = {
        "event_id": "early-user-turn",
        "role": "user",
        "content": "Can you explain Shadow Clone",
        "early": True,
    }
    repository.append_transcript(cid, [initial])
    reconciled = {
        **initial,
        "content": "Can you explain Shadow Clone?",
        "early": False,
        "reconciled": True,
    }
    repository.append_transcript(cid, [reconciled])

    with Session(db_engine) as db:
        row = db.get(Conversation, cid)
        assert row is not None
        assert row.transcript == [reconciled]
