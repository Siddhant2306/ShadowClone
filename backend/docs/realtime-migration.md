> Historical migration audit. Current real-time STT is Deepgram with interim drafts; see realtime-setup.md. Gnani remains cloned TTS.

# Real-time migration audit and implementation plan

## Audit (completed before implementation)

- FastAPI entry point: `app/main.py`; React/Vite entry point: `src/main.tsx`.
- Cookie sessions, origin checks, password hashing and user-owned resources already work.
- Supabase/PostgreSQL uses SQLAlchemy and migrations 001–004 for accounts, profiles,
  memories, consented voice embeddings, conversations and meeting context.
- Voice enrollment and previews use `app/gnani.py`. Preserve the enrolled embedding
  and `vachana-vc-v1`; do not substitute catalog voices.
- `reasoning.py` streams Ollama NDJSON but assembles the entire JSON reply before
  returning. It uses `hard_prompt.py`, context/memories, approval metadata and an
  echo check. Existing Anthropic and non-live conversation contracts remain.
- Google Meet uses tab capture → buffered WAV → WebSocket → REST transcription →
  full JSON reply → REST WAV synthesis → browser playback. Capture uses amplitude
  detection; queued old generations cannot currently be invalidated reliably.
- Direct microphone recording exists, but it is uploaded as a completed recording.
- Diagnostics already support request IDs, redaction and token counts. Content
  logging was locally enabled; the new production-oriented default will disable it.
- Docker Compose contains only a local PostgreSQL service, not media infrastructure.
  No LiveKit server, SIP trunk, telephone routing or Redis coordination is configured.

## Verified provider decisions

Official contracts checked 2026-11-19:

- https://docs.gnani.ai/api/STT/stt-websocket.md : persistent Prisma socket,
  1024-byte signed-16-bit mono PCM frames, `speech_start`, `processing`, and final
  `transcript` events. **Current Prisma returns final segments, not partial words.**
  The engine supports partial transcript events from other/future adapters but will
  not invent them for this provider.
- https://docs.gnani.ai/api/VC/vc-websocket.md : the existing embedding is supported
  by `wss://api.vachana.ai/api/v1/tts`, `vachana-vc-v1`, JSON/base64 audio chunks.
  Use raw PCM at 24 kHz; close an interrupted TTS socket to discard obsolete audio.
- https://docs.gnani.ai/livekit/introduction.md : evaluated LiveKit Agents/Gnani.
  Its documented TTS constructor selects catalog voices, not this embedding.
  For the first migration use the official direct Gnani WebSocket contracts and
  existing FastAPI transport. No new media server is required. LiveKit/SIP remains
  a future transport integration, not a falsely operational telephone service.
- Installed `websockets` 17.4 supports `additional_headers`; use a bounded major
  range explicitly in requirements. Existing httpx/asyncio cover reasoning and
  concurrency. No numpy/scipy/soundfile/Redis is necessary for this PCM path.

## Migration sequence and files

1. Add `app/realtime/` interfaces, phrase segmenter, Gnani adapters, shared reasoning
   streaming adapter, conversation engine, session manager and telephony interface.
2. Add authenticated `routes/realtime.py` alongside existing endpoints. Reuse
   models, consent, profile/voice identity and transaction-based session claims.
3. Add an opt-in React real-time microphone page and AudioWorklet PCM capture;
   preserve the Google Meet page, simulations, onboarding and design.
4. Add generation cancellation, bounded input/phrase/playback queues, played-audio
   acknowledgements, asynchronous persistence and latency metrics.
5. Test provider contracts with fakes, ordering/cancellation/isolation and browser
   transport/authentication; retain all existing tests.
6. Document rollout/rollback and an explicitly opt-in credential integration check.

No database schema migration or hosted infrastructure provisioning is required.
Deployment initially supports **one Uvicorn worker**: the in-process session registry
does not pretend to offer distributed coordination. Telephony is an authenticated
adapter boundary/configuration contract until a real SIP/media provider is selected.
