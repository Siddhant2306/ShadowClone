import { useEffect, useRef, useState } from "react";
import { RealtimeClient, type VoiceEvent } from "./realtimeClient";

export default function RealtimeVoice({ initialSource = "microphone", onLegacy }: { initialSource?: "microphone" | "tab"; onLegacy?: () => void }) {
  const client = useRef<RealtimeClient | null>(null);
  const startEpoch = useRef(0);
  const [active, setActive] = useState(false);
  const [consent, setConsent] = useState(false);
  const [context, setContext] = useState("");
  const [source, setSource] = useState<"microphone" | "tab">(initialSource);
  const [output, setOutput] = useState("");
  const [devices, setDevices] = useState<MediaDeviceInfo[]>([]);
  const [status, setStatus] = useState("Ready for a real-time conversation.");
  const [partial, setPartial] = useState("");
  const [error, setError] = useState("");
  const [messages, setMessages] = useState<{ role: string; text: string }[]>(
    [],
  );
  const [latency, setLatency] = useState<number | null>(null);
  const [turnLatency, setTurnLatency] = useState<number | null>(null);
  useEffect(
    () => () => {
      startEpoch.current++;
      void client.current?.stop();
    },
    [],
  );

  function receive(message: VoiceEvent) {
    if (message.type === "error")
      setError(message.message || "Connection error");
    if (message.type === "stopped") {
      setActive(false);
      setStatus("Stopped.");
    }
    if (message.type === "partial_transcript") setPartial(message.text || "");
    if (["transcript", "stopped", "reconnecting"].includes(message.type)) setPartial("");
    const labels: Record<string, string> = {
      ready: "Playing the AI disclosure before listening…",
      listening: "Listening. You can interrupt while the clone speaks.",
      speech_started: "Hearing you speak…",
      speech_ended: "You paused. Waiting for the end of your thought…",
      turn_finalized: "Your turn is complete. Preparing the response…",
      drafting: "Listening and preparing an answer as you speak…",
      early_committed: "Responding at a natural pause…",
      thinking: "Preparing an answer…",
      speaking: "Speaking…",
      INTERRUPTED: "Stopping the previous response…",
      RECEIVING_INTERIM_TRANSCRIPT: "Listening to your question…",
      WAITING_FOR_NATURAL_PAUSE: "Pausing to check whether your thought is complete…",
      PREPARING_RESPONSE: "Preparing a response…",
      RECONCILING_FINAL_TRANSCRIPT: "Checking the final transcript…",
      LISTENING: "Listening. You can interrupt while the clone speaks.",
      reconnecting: "Reconnecting speech audio…",
      turn_complete: "Listening. Ask your next question.",
    };
    if (labels[message.type]) setStatus(labels[message.type]);
    if (message.type === "turn_state" && message.state && labels[message.state])
      setStatus(labels[message.state]);
    if (
      (message.type === "transcript" || message.type === "reply") &&
      message.text
    ) {
      setMessages((items) =>
        [
          ...items,
          {
            role: message.type === "transcript" ? "You" : "AI assistant",
            text: message.text!,
          },
        ].slice(-80),
      );
    }
    if (message.metrics?.time_to_first_audible_ms != null)
      setLatency(message.metrics.time_to_first_audible_ms);
    if (message.metrics?.time_to_first_audible_from_turn_ms != null)
      setTurnLatency(message.metrics.time_to_first_audible_from_turn_ms);
  }

  async function start() {
    if (source === "tab" && !output) {
      setError("Select the virtual cable audio output for the shared meeting.");
      return;
    }
    const epoch = ++startEpoch.current;
    setError("");
    setLatency(null);
    setTurnLatency(null);
    setActive(true);
    setMessages([]);
    let id: string | undefined;
    try {
      const response = await fetch("/api/realtime/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ participants_consented: consent, context }),
      });
      const data = await response.json();
      if (!response.ok)
        throw new Error(
          typeof data.detail === "string"
            ? data.detail
            : "Could not start session.",
        );
      id = data.id;
      if (epoch !== startEpoch.current) {
        await fetch(`/api/conversations/${id}/end`, { method: "POST" });
        return;
      }
      const next = new RealtimeClient(receive);
      client.current = next;
      await next.start(data.id, source, output, data.audio_format);
    } catch (reason) {
      await client.current?.stop();
      setActive(false);
      if (id)
        await fetch(`/api/conversations/${id}/end`, { method: "POST" }).catch(
          () => {},
        );
      setError(
        reason instanceof Error
          ? reason.message
          : "Could not start microphone.",
      );
    }
  }

  return (
    <section className="meeting-assistant">
      {onLegacy && !active && <button className="button button-outline" onClick={onLegacy}>Use previous meeting mode</button>}
      <p className="eyebrow">STREAMING VOICE · DISCLOSED AI</p>
      <h1>Real-time conversation.</h1>
      <p>
        Talk naturally with your enrolled voice clone. Replies play as audio
        arrives, and you can interrupt to change direction. Use headphones to
        reduce echo.
      </p>
      <label>
        Audio source
        <select
          disabled={active}
          value={source}
          onChange={(e) => setSource(e.target.value as "microphone" | "tab")}
        >
          <option value="microphone">My microphone</option>
          <option value="tab">Shared meeting tab</option>
        </select>
      </label>
      <label>
        Audio output
        <select
          disabled={active}
          value={output}
          onChange={(e) => setOutput(e.target.value)}
        >
          <option value="">Default speakers / headphones</option>
          {devices.map((d) => (
            <option key={d.deviceId} value={d.deviceId}>
              {d.label || "Audio output"}
            </option>
          ))}
        </select>
      </label>
      <button
        className="button button-outline"
        disabled={active}
        onClick={() => {
          void navigator.mediaDevices
            .enumerateDevices()
            .then((items) =>
              setDevices(items.filter((d) => d.kind === "audiooutput")),
            )
            .catch(() => setError("Could not list audio outputs."));
        }}
      >
        Refresh audio outputs
      </button>
      {source === "tab" && (
        <p>
          Share the meeting tab with audio. Choose your virtual cable output
          here and its recording endpoint as the meeting microphone.
        </p>
      )}
      <label>
        Conversation context
        <textarea
          maxLength={8000}
          disabled={active}
          value={context}
          onChange={(e) => setContext(e.target.value)}
        />
      </label>
      <label className="meeting-consent">
        <input
          type="checkbox"
          checked={consent}
          disabled={active}
          onChange={(e) => setConsent(e.target.checked)}
        />
        Everyone participating knows this is an AI voice clone and consents to
        audio processing and saved transcripts.
      </label>
      {!active ? (
        <button
          className="button button-primary"
          disabled={!consent}
          onClick={() => void start()}
        >
          Start real-time conversation
        </button>
      ) : (
        <>
          <button
            className="button button-outline"
            onClick={() => client.current?.interrupt()}
          >
            Interrupt reply
          </button>
          <button
            className="button button-danger"
            onClick={() => {
              startEpoch.current++;
              void client.current?.stop();
              setActive(false);
              setStatus("Stopped.");
            }}
          >
            Stop conversation
          </button>
        </>
      )}
      <p role="status">{status}</p>
      {partial && <p aria-live="polite">Hearing: {partial}</p>}
      {(latency !== null || turnLatency !== null) && (
        <p>
          {turnLatency !== null &&
            `First audio was scheduled ${(turnLatency / 1000).toFixed(2)} seconds after you started speaking.`}
          {latency !== null &&
            ` First audio was scheduled ${(latency / 1000).toFixed(2)} seconds after the final transcript.`}
          {" These are playback-scheduling estimates, not a measurement at your ears."}
        </p>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <div className="meeting-transcript">
        {messages.map((message, i) => (
          <article key={i}>
            <small>{message.role}</small>
            <p>{message.text}</p>
          </article>
        ))}
      </div>
    </section>
  );
}
