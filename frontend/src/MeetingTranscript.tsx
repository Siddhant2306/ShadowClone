import { useEffect, useRef, useState } from "react";
import { MeetingTranscriptClient, type MeetingTranscriptEvent } from "./MeetingTranscriptClient";

type Line = { speaker: string; text: string };

export default function MeetingTranscript() {
  const client = useRef<MeetingTranscriptClient | null>(null);
  const [source, setSource] = useState<"microphone" | "tab">("tab");
  const [consent, setConsent] = useState(false);
  const [active, setActive] = useState(false);
  const [status, setStatus] = useState("Ready to transcribe a meeting.");
  const [error, setError] = useState("");
  const [partial, setPartial] = useState("");
  const [partialSpeaker, setPartialSpeaker] = useState("Speaker");
  const [lines, setLines] = useState<Line[]>([]);

  useEffect(() => () => { void client.current?.stop(); }, []);

  function receive(event: MeetingTranscriptEvent) {
    if (event.type === "error") setError(event.message || "Transcription failed.");
    if (event.type === "listening") setStatus("Listening and transcribing live.");
    if (event.type === "partial") {
      setPartial(event.text || "");
      setPartialSpeaker(event.speaker_id == null ? "Speaker" : `Speaker ${event.speaker_id + 1}`);
    }
    if (event.type === "final" && event.text?.trim()) {
      const speaker = event.speaker_id == null ? "Speaker" : `Speaker ${event.speaker_id + 1}`;
      setLines((current) => [...current, { speaker, text: event.text!.trim() }]);
      setPartial("");
    }
    if (event.type === "stopped") { setActive(false); setPartial(""); setStatus("Transcription stopped."); }
  }

  async function start() {
    setError(""); setLines([]); setPartial(""); setActive(true);
    const next = new MeetingTranscriptClient(receive);
    client.current = next;
    try { await next.start(source); }
    catch (reason) {
      await next.stop();
      setActive(false);
      setError(reason instanceof Error ? reason.message : "Could not start transcription.");
    }
  }

  function download() {
    const body = lines.map((line) => `${line.speaker}: ${line.text}`).join("\n");
    const url = URL.createObjectURL(new Blob([body], { type: "text/plain;charset=utf-8" }));
    const link = document.createElement("a"); link.href = url; link.download = "meeting-transcript.txt"; link.click(); URL.revokeObjectURL(url);
  }

  return <section className="meeting-assistant meeting-transcript-page">
    <p className="eyebrow">LIVE TRANSCRIPTION · SPEAKER DETECTION</p>
    <h1>Meeting transcript.</h1>
    <p>Capture a meeting or conversation from any app, get live transcript updates, and separate turns by detected voice.</p>
    <aside className="meeting-notice"><strong>Participant consent</strong><br />Tell everyone before recording. Audio is streamed to the configured speech recognition provider for transcription.</aside>
    <label>Audio source<select disabled={active} value={source} onChange={(e) => setSource(e.target.value as "microphone" | "tab")}>
      <option value="tab">Shared meeting tab or window</option><option value="microphone">Microphone</option>
    </select></label>
    {source === "tab" && <p>In the share dialog, select the meeting tab and turn on tab audio.</p>}
    <label className="meeting-consent"><input type="checkbox" checked={consent} disabled={active} onChange={(e) => setConsent(e.target.checked)} />Everyone in the meeting has agreed to live audio transcription.</label>
    {!active ? <button className="button button-primary" disabled={!consent} onClick={() => void start()}>Start live transcript</button> : <button className="button button-danger" onClick={() => void client.current?.stop()}>Stop transcription</button>}
    <p className="meeting-status" role="status">{status}</p>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="meeting-transcript" aria-live="polite">
      {lines.length === 0 && !partial && <p>Your transcript will appear here as people speak.</p>}
      {lines.map((line, index) => <article key={`${index}-${line.speaker}`}><strong>{line.speaker}</strong><p>{line.text}</p></article>)}
      {partial && <article className="transcript-pending"><strong>{partialSpeaker} · live</strong><p>{partial}</p></article>}
    </div>
    {lines.length > 0 && <button className="button button-outline" onClick={download}>Download transcript</button>}
  </section>;
}
