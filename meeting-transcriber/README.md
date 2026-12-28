# Meeting Transcriber

A standalone, local-first meeting audio recorder and live transcript workspace. This project does not import Shadow Clone and has no Gnani, Deepgram, or cloud speech provider integration.

## Current state

- Record microphone or shared-tab audio in the browser and save an audio-only recording locally.
- Download finalized transcript lines as a text file.
- The IndicConformer 600M model loads once at app startup, warms up on CUDA, and remains resident in GPU memory.
- Streaming audio is decoded in short CTC windows; interim results refresh during speech and final lines are committed at pauses.
- The app requires CUDA and refuses to fall back to CPU.

IndicConformer transcribes speech but does not identify speakers. Transcript entries currently use a generic speaker label. Reliable per-person labels require a separate diarization model or pipeline.

## Transcript session states

Each live connection uses an explicit state machine: `IDLE → CONNECTING → CAPTURING ↔ TRANSCRIBING → FINALIZING → STOPPED`. `ERROR` is terminal for that connection; retrying creates a new connection from `IDLE`. The server validates transitions in `meeting_transcriber/state_machine.py` and sends state updates to the UI.

## Run

```powershell
cd meeting-transcriber
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m pip install -r requirements-gpu.txt
python -m uvicorn meeting_transcriber.app:app --host 127.0.0.1 --port 8765
```

Open <http://127.0.0.1:8765>. Audio recording stays in the browser and is downloaded to the device when stopped. The web app binds to localhost by default. First startup downloads the model into the Hugging Face cache; after that, it loads from the local cache. Select the spoken Indic language in the app.

## Model and GPU

The app uses AI4Bharat's documented `AutoModel.from_pretrained(..., trust_remote_code=True)` call and CTC decoding. It checks PyTorch CUDA and ONNX Runtime's CUDA execution provider before loading, warms up the CTC path, and keeps one process-wide model instance alive. If CUDA is unavailable, startup status explains the problem and no CPU model is loaded.

`requirements-gpu.txt` targets Windows NVIDIA CUDA 12.8 wheels and Python 3.13. The GPU packages are installed separately because the PyTorch CUDA wheel index is platform-specific. The model uses custom Hugging Face code; install from the official model ID and review its model card if changing revisions.
