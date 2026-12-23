# Running real-time Shadow Clone

## What changed

The **Real-time voice** page supports microphone conversations and shared-tab audio.
**Live meeting** now opens the streaming path with tab capture selected. Its **Use
previous meeting mode** button opens the original implementation. Uploaded recordings,
voice enrollment, profiles, memories and approval-led simulations are preserved.

AudioWorklet → configurable mono PCM16 frames → authenticated FastAPI WebSocket → persistent
Deepgram interim transcripts → speculative Gnani draft → final-match check → phrase queue →
persistent Gnani cloned-voice TTS socket → 24 kHz PCM playback.

This uses your existing `vachana-vc-v1` embedding. No catalog voice is substituted.
There is no extra LLM rewrite pass. Real-time approval requests produce a fixed
confirmation-needed message; proposed commitments are not spoken. The old
simulation review/approval workflow is unchanged.

## Start

Use Python 3.11 or newer (verified here with 3.13). From the repository folder:

```powershell
.\.venv\Scripts\python.exe -m pip install -r .\backend\requirements.txt
```

Retain the existing database and Gnani settings in `backend/.env`:

```env
GNANI_LLM_MODEL=evon-v3.5
REALTIME_ENABLED=true
DEEPGRAM_API_KEY=your_deepgram_key
REALTIME_PHRASE_MIN_WORDS=5
REALTIME_MAX_RESPONSE_WORDS=120
REALTIME_SPEECH_START_MS=40
REALTIME_NATURAL_PAUSE_MS=350
REALTIME_TURN_SILENCE_MS=900
REALTIME_STABILITY_MS=250
REALTIME_FINAL_WAIT_MS=100
REALTIME_FINAL_TIMEOUT_MS=1800
REALTIME_MAX_DRAFT_MS=2500
REALTIME_MIN_CONFIDENCE=0.75
REALTIME_DRAFT_MIN_CHARS=12
DEBUG_LOGGING=true
DEBUG_LOG_CONTENT=false
```

`DEEPGRAM_API_KEY`, `GNANI_API_KEY` and `DATABASE_URL` stay server-side.
Deepgram supplies recognition. `GNANI_API_KEY` powers cloned-voice TTS and
streaming Gnani reasoning; ensure the key has LLM API access as well as TTS access.
`REALTIME_NATURAL_PAUSE_MS` is a provisional local pause signal used for drafting.
`REALTIME_TURN_SILENCE_MS` controls Deepgram endpointing (400–2500 ms, default
900 ms); a short pause can emit `speech_ended`, while `turn_finalized` follows
the provider's finalized transcript after the silence window. Speaking again
interrupts the current reply through the separate interrupt event.
`REALTIME_MAX_RESPONSE_WORDS` sets the usual spoken reply target (30–300 words,
default 120); the model's token budget scales with it.

The default input is 16 kHz, mono, signed 16-bit little-endian PCM in 512-sample
frames (32 ms per frame). `POST /api/realtime/sessions` returns this format to
the browser. Override it with `REALTIME_INPUT_SAMPLE_RATE` (8000, 16000, 24000,
32000, 44100 or 48000) and `REALTIME_INPUT_FRAME_SAMPLES` (128–2048). The browser
requests that sample rate from `AudioContext` and stops with a clear error if
the device cannot provide it.

Each client-to-server binary packet is: 16 raw session-ID bytes, a 4-byte
big-endian sequence number, then one little-endian PCM16 frame. The backend
checks the session and contiguous sequence before forwarding only the PCM frame
to Deepgram. Sequence numbering restarts on WebSocket reconnect; a reconnect
uses the same session ID and session endpoint.

Start the backend and frontend in two terminals:

```powershell
cd C:\Users\Siddhant\ShadowClone\backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```powershell
cd C:\Users\Siddhant\ShadowClone\frontend
npm.cmd run dev
```

Open http://localhost:5173, sign in, enroll your voice if necessary, and choose
**Real-time voice**. Select microphone or shared meeting tab, supply context,
confirm consent, and start. The disclosure must finish before capture is enabled.
Use headphones for microphone mode. For shared-tab meetings, route output through
the virtual audio cable and select its recording endpoint in the meeting app.

**There is no separate LiveKit worker in this migration.** The asynchronous session
engine runs inside FastAPI. Run a single Uvicorn worker. A LiveKit server, Redis,
SIP trunk and media worker have not been provisioned or silently assumed.
Use HTTPS/WSS outside localhost so browser microphone access works. The existing
Vite development proxy already forwards `/api` WebSockets to port 8000.

## Session behavior

- Each connection validates origin, session cookie, ownership and enrolled voice.
  A database compare-and-set prevents two connections claiming one conversation.
- Maximum 20 connected sessions per process, two per user, 15 minutes per browser
  session (also bounded by login expiry). Provider account limits may be lower.
- The new route family is `/api/realtime/config`, `POST /api/realtime/sessions`,
  and `/api/realtime/sessions/{id}/media` (WebSocket).
- Client input frames are exactly 1024 bytes (512 PCM16 samples) every 32 ms.
  Outgoing binary packets have two unsigned big-endian 32-bit integers:
  generation ID and sequence ID, followed by little-endian PCM16 audio at 24 kHz.
- Input queue: eight frames. Phrase queue: four phrases. Playback credit: eight
  packets. Each provider packet is split to at most 4096 PCM bytes. Queue overflow
  or stalled playback fails explicitly instead of accumulating stale audio.
- Client speech detection stops local playback immediately. Provider `speech_start`
  also cancels old LLM/TTS tasks. A new generation ID rejects late old packets.
- Only browser-acknowledged **complete phrases** are saved as assistant speech.
  A phrase interrupted midway is not claimed as a fully delivered phrase; partial
  phrase wording is deliberately omitted because no reliable word/audio alignment
  is provided by this clone endpoint. User messages are saved on final transcription.
- Persistence runs outside the audio path with bounded buffering and idempotent
  event IDs. In-memory history is limited to 24 entries; older records stay in the DB.
- Transient STT disconnects retry three times with backoff. Queued stale audio is
  discarded, never replayed as a new utterance. TTS failures stop that reply; the next
  reply opens a fresh socket rather than replaying possibly spoken audio.
- Browser connection loss attempts three reconnects, revalidates login, and repeats
  disclosure. Stop/start manually if reconnect fails. Starting a fresh session is
  necessary after expiry, authentication rejection, or a completed session.

## Streaming limits that matter

Deepgram supplies interim transcripts during speech. A bounded turn manager combines
those revisions with browser-side VAD pauses. On a pause it checks transcript stability,
rejects obvious unfinished endings (for example, “and also…”), and may commit only a
completed, final-validated draft whose model-reported confidence meets the configured
threshold. The model's confidence is not calibrated; it is one conservative gate, not
a guarantee of correctness. Approval-required answers are never committed early.

The default browser speech-start threshold is 40 ms, natural pause is 350 ms, transcript
stability is 250 ms, final-event grace is 100 ms, final reconciliation timeout is
1,800 ms, draft maximum age is 2,500 ms, and minimum draft confidence is 0.75. Drafts
start after 12 normalized characters have stabilized; there is no fixed four-word
trigger. These are starting values, not universal optima. Set the corresponding
`REALTIME_*` variables above and restart the backend to tune them. The worklet receives
the speech-start and pause thresholds from the WebSocket `ready` event.

An early answer can commit once approval/confidence metadata is validated, the first
answer text arrives, and the pause/completeness checks still pass. It then uses the
existing phrase-by-phrase LLM/TTS stream; it does not wait for the full draft. Full
structured-output and echo checks continue while streaming. A later model-format failure
stops remaining audio, but already played speech cannot be recalled. If speech resumes
or a newer interim revision changes the question, active generation/audio is canceled.
If a final segment still ends in an obvious continuation (such as “and also” or “because”),
the engine keeps that text pending and joins it with the next recognized segment instead
of answering the fragment.
When the final transcript arrives, it updates the same persisted user event; a changed
final cancels any remaining old response and generates from the confirmed text. If no
final arrives before the reconciliation timeout, the event is logged and marked rather
than silently treated as confirmed. Ordinary final-transcript turns retain
phrase-by-phrase LLM/TTS streaming.

Gnani must emit approval metadata before `response_text`. The schema, hard prompt,
and incremental parser enforce that ordering before releasing speech. Wrong field
order fails closed. Once spoken, a phrase cannot be retracted; a later malformed
response cancels remaining audio. This is an inherent difference from the old
whole-response validation flow. Echoed question prefixes are held before speech.

500–800 ms is an engineering target, not a measured guarantee. The local qwen3:4b
smoke test returned valid structured streaming output but took about 20 seconds in
the checked run. Model load time, CPU/GPU speed, context size, provider latency and
voice quality affect actual latency. Real Gnani/account and physical playback timing
still require a live test; no paid provider calls were used in ordinary tests.

## Metrics and logs

`realtime.turn.metrics` includes input/transcript, finalization, first LLM token,
first phrase, first TTS audio, browser-reported first playback and completion times.
Derived metrics include STT latency when reported, transcript processing delay,
LLM TTFT, TTS TTFA, first-audible latency and total response duration. Browser playout
timing is an acknowledgement of scheduled audio start, not an external microphone
measurement. `time_to_first_audible_from_turn_ms` measures from the first captured
turn audio; `time_to_first_audible_ms` measures from final transcription. Early commits
may happen before final transcription, which is marked separately. `realtime.playback.stopped`
and browser debug events measure local playback-stop handling, not acoustic output.
Token counts come from Gnani's final event when provided; interrupted calls may not report them.

```powershell
Get-Content .\backend\logs\debug.jsonl -Tail 30 -Wait
```

Raw conversation logging is now **off by default**, including in local `.env`.
Temporarily set `DEBUG_LOG_CONTENT=true` and restart only when content inspection
is needed. Passwords, keys, cookies, voice embeddings and raw audio remain excluded.

## Telephone integration boundary

`app/realtime/telephony.py` implements admission into the **same ConversationEngine**.
A provider adapter must supply verified call metadata/owner routing, a consented
voice embedding, a disclosure, a persistence callback, and media/playout callbacks.
Unsigned/unconfigured admission is rejected. Tests cover admission and cleanup.

**Real incoming calls are not operational.** No phone number, SIP trunk, LiveKit
server, webhook signature scheme or gateway credentials have been supplied. A real
gateway must verify signatures and caller permissions, decode its codec to mono
8 kHz PCM16 frames paced at 64 ms, convert 24 kHz output to its required codec, relay
interruptions and acknowledge actual playback. It must call `disconnected()` on hangup
and enforce call-duration limits. No browser identity or arbitrary caller-provided
user ID may be trusted to select a clone. The existing `TELEPHONY_PROVIDER` and
`TELEPHONY_API_KEY` placeholders are not a live telephone integration.

## Verification and rollback

```powershell
# From backend: mock-provider and existing regression tests
..\.venv\Scripts\python.exe -m pytest -q

# From frontend
npm.cmd test
npm.cmd run build
```

The real provider integration check is separate and **uses paid Gnani and Deepgram APIs**.
Run it alone after choosing your own enrolled account ID:

```powershell
# From backend; this checks cloned TTS streaming and the STT handshake.
$env:RUN_REALTIME_INTEGRATION = '1'
$env:REALTIME_TEST_USER_ID = 'YOUR_OWN_ACCOUNT_ID'
..\.venv\Scripts\python.exe -m pytest tests/test_realtime_integration.py -q
Remove-Item Env:RUN_REALTIME_INTEGRATION
Remove-Item Env:REALTIME_TEST_USER_ID
```

For a manual acceptance check: ask a question, interrupt mid-answer, verify the old
audio stops, ask a follow-up, and inspect saved history for completed phrases only.
Open a second signed-in browser session to check isolation. Test disconnect/reconnect
and verify that failed auth or a stopped session cannot resume media.

Rollback: set `REALTIME_ENABLED=false`, restart FastAPI, and use **Live meeting →
Use previous meeting mode**, or the Conversations page. No schema rollback or voice re-enrollment is
needed. After a process crash, a session left `live` should be ended using the
existing conversation End action; active sessions aren't recovered across crashes.

## Interim recognition and speculative answers (current)

Set `DEEPGRAM_API_KEY` in `backend/.env`, retain `GNANI_API_KEY`, then restart
backend and frontend. Use **Real-time voice** or **Live meeting**, not the previous
meeting mode. Live microphone audio now goes to Deepgram Nova-3 multilingual
recognition (Hindi and English); Gnani still receives the enrolled speaker embedding
for cloned TTS. This requires a Deepgram account with STT credits.

Interim transcripts appear as “Hearing”. A sufficiently long stable revision starts a
bounded text draft with the same hard prompt and context as final answers. Revised
transcripts cancel the old draft. No speculative text is spoken or stored unless the
natural-pause and completeness checks pass and the full draft is validated. Otherwise,
at the utterance boundary only a matching normalized transcript can reuse the draft;
a changed final question starts fresh. Punctuation/case changes alone do not invalidate
it. Speech endpointing is 500 ms, with a 1000 ms utterance-end fallback. Short pauses
can still split a long question; incomplete-ending checks are heuristic and require
real-recording evaluation before being treated as reliable for every language/accent.

Logs include `realtime.draft.started`, `.cancelled`, `.reused` and turn metrics.
This reduces remaining work after speech ends when a draft matches; it cannot promise
instant playback while Gnani is streaming or when the final question changes.
Legacy record-and-submit endpoints retain their existing Gnani STT behavior.

Provider contracts: https://developers.deepgram.com/docs/understand-endpointing-interim-results
and https://developers.deepgram.com/docs/nova-3-language-prompting .
