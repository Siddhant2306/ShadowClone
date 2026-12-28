import { debugEvent } from "./debug";

export type VoiceEvent = {
  type: string;
  session_id?: string;
  turn_id?: string;
  revision?: number;
  text?: string;
  message?: string;
  state?: string;
  generation?: number;
  metrics?: Record<string, number | null>;
  natural_pause_ms?: number;
  speech_start_ms?: number;
};

export type RealtimeAudioFormat = {
  sample_rate: number;
  channels: number;
  sample_format: "pcm_s16le";
  frame_samples: number;
};

export class RealtimeClient {
  private socket?: WebSocket;
  private context?: AudioContext;
  private stream?: MediaStream;
  private capture?: AudioWorkletNode;
  private source?: MediaStreamAudioSourceNode;
  private nodes = new Set<AudioBufferSourceNode>();
  private timers = new Set<ReturnType<typeof setTimeout>>();
  private generation = 0;
  private nextSequence = 1;
  private nextTime = 0;
  private discard = false;
  private listening = false;
  private stopped = false;
  private connectedOnce = false;
  private reconnects = 0;
  private reconnectTimer?: ReturnType<typeof setTimeout>;
  private ended = new Set<number>();
  private acknowledged = 0;
  private id = "";
  private sessionBytes = new Uint8Array(16);
  private inputSequence = 0;
  private inputFrameSamples = 512;
  private inputSampleRate = 16000;

  constructor(private event: (event: VoiceEvent) => void) {}

  async start(
    id: string,
    source: "microphone" | "tab",
    outputDevice = "",
    format: RealtimeAudioFormat = {
      sample_rate: 16000,
      channels: 1,
      sample_format: "pcm_s16le",
      frame_samples: 512,
    },
  ) {
    if (!/^[0-9a-f]{32}$/i.test(id))
      throw new Error("The server returned an invalid session ID.");
    if (
      format.channels !== 1 ||
      format.sample_format !== "pcm_s16le" ||
      !Number.isInteger(format.sample_rate) ||
      !Number.isInteger(format.frame_samples)
    )
      throw new Error("The server returned an unsupported audio format.");
    this.id = id;
    this.inputSampleRate = format.sample_rate;
    this.inputFrameSamples = format.frame_samples;
    for (let i = 0; i < this.sessionBytes.length; i++)
      this.sessionBytes[i] = Number.parseInt(id.slice(i * 2, i * 2 + 2), 16);
    this.stopped = false;
    this.context = new AudioContext({ sampleRate: this.inputSampleRate });
    await this.context.resume();
    if (this.stopped) return;
    if (this.context.sampleRate !== this.inputSampleRate)
      throw new Error(`This browser cannot capture at ${this.inputSampleRate} Hz.`);
    if (outputDevice) {
      const routable = this.context as AudioContext & {
        setSinkId?: (id: string) => Promise<void>;
      };
      if (!routable.setSinkId)
        throw new Error("This browser cannot select an audio output.");
      await routable.setSinkId(outputDevice);
    }
    this.stream =
      source === "tab"
        ? await navigator.mediaDevices.getDisplayMedia({
            video: true,
            audio: true,
          })
        : await navigator.mediaDevices.getUserMedia({
            audio: {
              channelCount: 1,
              echoCancellation: true,
              noiseSuppression: true,
            },
            video: false,
          });
    if (this.stopped) {
      this.stream.getTracks().forEach((track) => track.stop());
      return;
    }
    if (!this.stream.getAudioTracks().length)
      throw new Error("No audio source was shared.");
    this.stream.getTracks().forEach((track) =>
      track.addEventListener("ended", () => {
        void this.stop();
        this.event({ type: "stopped" });
      }),
    );
    await this.context.audioWorklet.addModule("/audio/pcm-capture.js");
    if (this.stopped) return;
    this.capture = new AudioWorkletNode(this.context, "pcm-capture");
    this.capture.port.postMessage({ frameSamples: this.inputFrameSamples });
    this.source = this.context.createMediaStreamSource(this.stream);
    this.source.connect(this.capture);
    // Worklet produces silent output; this keeps the capture graph active without mic feedback.
    this.capture.connect(this.context.destination);
    this.capture.port.onmessage = ({ data }) => {
      if (!this.listening || this.socket?.readyState !== WebSocket.OPEN) return;
      if (data.type === "speech_start") {
        this.interrupt("user_speech");
      } else if (data.type === "speech_pause") {
        this.send({ type: "speech_pause" });
      } else if (data.type === "pcm") {
        if (this.socket.bufferedAmount > 16384) {
          this.event({
            type: "error",
            message:
              "Audio network is too slow. Reconnect to avoid delayed speech.",
          });
          void this.stop();
          return;
        }
        const sequence = ++this.inputSequence;
        if (sequence > 0xffffffff) {
          this.event({ type: "error", message: "Audio sequence limit reached. Restart the session." });
          void this.stop();
          return;
        }
        const packet = new Uint8Array(20 + data.buffer.byteLength);
        packet.set(this.sessionBytes, 0);
        new DataView(packet.buffer).setUint32(16, sequence);
        packet.set(new Uint8Array(data.buffer), 20);
        this.socket.send(packet.buffer);
      }
    };
    this.connect();
  }

  private connect() {
    if (this.stopped) return;
    this.inputSequence = 0;
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(
      `${scheme}//${location.host}/api/realtime/sessions/${this.id}/media`,
    );
    this.socket = socket;
    socket.binaryType = "arraybuffer";
    socket.onmessage = ({ data }) => {
      if (socket !== this.socket || this.stopped) return;
      if (data instanceof ArrayBuffer) {
        this.play(data);
        return;
      }
      let message: VoiceEvent;
      try {
        message = JSON.parse(data);
      } catch {
        this.event({ type: "error", message: "Invalid session event." });
        return;
      }
      if (message.session_id && message.session_id !== this.id) return;
      debugEvent("realtime.event", {
        type: message.type,
        generation: message.generation,
      });
      if (message.type === "ready") {
        this.connectedOnce = true;
        if (
          typeof message.natural_pause_ms === "number" &&
          typeof message.speech_start_ms === "number"
        )
          this.capture?.port.postMessage({
            naturalPauseMs: message.natural_pause_ms,
            speechStartMs: message.speech_start_ms,
          });
      }
      if (
        message.type === "interrupt" &&
        typeof message.generation === "number"
      ) {
        const started = performance.now();
        this.stopPlayback();
        this.generation = message.generation;
        this.nextSequence = 1;
        this.acknowledged = 0;
        this.ended.clear();
        this.discard = false;
        this.send({
          type: "playback_stopped",
          generation: this.generation,
          latency_ms: performance.now() - started,
        });
      }
      if (message.type === "listening") {
        this.setListening(true);
        this.reconnects = 0;
      }
      if (message.type === "reconnecting") {
        this.setListening(false);
        this.stopPlayback();
      }
      this.event(message);
    };
    socket.onerror = () =>
      this.event({ type: "error", message: "Real-time connection failed." });
    socket.onclose = () => {
      if (socket !== this.socket || this.stopped) return;
      this.setListening(false);
      this.stopPlayback();
      if (this.connectedOnce && this.reconnects < 3) {
        this.event({ type: "reconnecting" });
        this.reconnectTimer = setTimeout(
          () => this.connect(),
          1000 * 2 ** this.reconnects++,
        );
      } else {
        this.event({
          type: "error",
          message: "Session disconnected. Stop and start a new conversation.",
        });
        void this.stop();
        this.event({ type: "stopped" });
      }
    };
  }

  private setListening(value: boolean) {
    this.listening = value;
    this.capture?.port.postMessage({ enabled: value });
  }

  private send(data: Record<string, unknown>) {
    if (this.socket?.readyState === WebSocket.OPEN)
      this.socket.send(JSON.stringify(data));
  }

  interrupt(cause?: "user_speech") {
    if (!this.listening || this.discard) return;
    const started = performance.now();
    this.discard = true;
    this.stopPlayback();
    this.send({ type: "interrupt", ...(cause ? { cause } : {}) });
    debugEvent("realtime.local_playback_stopped", {
      latencyMs: performance.now() - started,
    });
  }

  private play(packet: ArrayBuffer) {
    const context = this.context;
    if (!context || this.discard || packet.byteLength < 10) return;
    const view = new DataView(packet);
    const generation = view.getUint32(0),
      sequence = view.getUint32(4);
    if (generation !== this.generation) return;
    if (sequence !== this.nextSequence || (packet.byteLength - 8) % 2 !== 0) {
      this.event({
        type: "error",
        message: "Audio arrived out of order. Please reconnect.",
      });
      void this.stop();
      return;
    }
    this.nextSequence++;
    const samples = (packet.byteLength - 8) / 2;
    const buffer = context.createBuffer(1, samples, 24000);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < samples; i++)
      channel[i] = view.getInt16(8 + i * 2, true) / 32768;
    const start = Math.max(context.currentTime + 0.02, this.nextTime);
    if (start - context.currentTime > 2 || this.nodes.size >= 16) {
      this.event({
        type: "error",
        message: "Playback is falling behind. Please reconnect.",
      });
      void this.stop();
      return;
    }
    const node = context.createBufferSource();
    node.buffer = buffer;
    node.connect(context.destination);
    this.nodes.add(node);
    this.nextTime = start + buffer.duration;
    if (sequence === 1) {
      const timer = setTimeout(
        () => {
          this.timers.delete(timer);
          if (
            generation === this.generation &&
            !this.discard &&
            context.state === "running"
          ) {
            this.send({ type: "playback_started", generation });
            this.event({ type: "speaking" });
          }
        },
        Math.max(0, (start - context.currentTime) * 1000),
      );
      this.timers.add(timer);
    }
    node.onended = () => {
      node.disconnect();
      this.nodes.delete(node);
      if (generation !== this.generation || this.discard || this.stopped)
        return;
      this.ended.add(sequence);
      while (this.ended.delete(this.acknowledged + 1)) {
        this.acknowledged++;
        this.send({ type: "played", generation, sequence: this.acknowledged });
      }
    };
    node.start(start);
  }

  private stopPlayback() {
    for (const timer of this.timers) clearTimeout(timer);
    this.timers.clear();
    for (const node of this.nodes) {
      node.onended = null;
      try {
        node.stop();
      } catch {
        /* already ended */
      }
      node.disconnect();
    }
    this.nodes.clear();
    this.nextTime = 0;
  }

  async stop() {
    this.stopped = true;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.setListening(false);
    this.stopPlayback();
    this.send({ type: "stop" });
    this.socket?.close();
    this.capture?.disconnect();
    this.source?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    if (this.context && this.context.state !== "closed")
      await this.context.close();
  }
}
