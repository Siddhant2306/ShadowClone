export type MeetingTranscriptEvent = {
  type: string;
  text?: string;
  speaker_id?: number | null;
  message?: string;
};

export class MeetingTranscriptClient {
  private socket?: WebSocket;
  private context?: AudioContext;
  private stream?: MediaStream;
  private source?: MediaStreamAudioSourceNode;
  private capture?: AudioWorkletNode;
  private stopped = false;

  constructor(private onEvent: (event: MeetingTranscriptEvent) => void) {}

  async start(sourceType: "microphone" | "tab") {
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${scheme}//${location.host}/api/meeting-transcript/media?consent=yes`);
    this.socket = socket;
    await new Promise<void>((resolve, reject) => {
      socket.onmessage = ({ data }) => {
        const event = JSON.parse(data) as MeetingTranscriptEvent & { sample_rate?: number; frame_samples?: number };
        if (event.type === "ready") {
          void this.startCapture(sourceType, event.sample_rate!, event.frame_samples!).then(resolve, reject);
        } else this.onEvent(event);
      };
      socket.onerror = () => reject(new Error("Could not connect to live transcription."));
      socket.onclose = () => {
        if (!this.stopped) this.onEvent({ type: "error", message: "Transcription connection closed." });
      };
    });
  }

  private async startCapture(sourceType: "microphone" | "tab", sampleRate: number, frameSamples: number) {
    this.context = new AudioContext({ sampleRate });
    await this.context.resume();
    if (this.context.sampleRate !== sampleRate) throw new Error(`This browser cannot capture at ${sampleRate} Hz.`);
    this.stream = sourceType === "tab"
      ? await navigator.mediaDevices.getDisplayMedia({ video: true, audio: true })
      : await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true }, video: false });
    if (!this.stream.getAudioTracks().length) throw new Error("No audio source was shared.");
    this.stream.getTracks().forEach((track) => track.addEventListener("ended", () => void this.stop()));
    await this.context.audioWorklet.addModule("/audio/pcm-capture.js");
    this.capture = new AudioWorkletNode(this.context, "pcm-capture");
    this.capture.port.postMessage({ frameSamples });
    this.capture.port.postMessage({ enabled: true });
    this.source = this.context.createMediaStreamSource(this.stream);
    this.source.connect(this.capture);
    this.capture.connect(this.context.destination);
    this.capture.port.onmessage = ({ data }) => {
      if (data.type === "pcm" && this.socket?.readyState === WebSocket.OPEN)
        this.socket.send(data.buffer);
    };
    this.onEvent({ type: "listening" });
  }

  async stop() {
    if (this.stopped) return;
    this.stopped = true;
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send("stop");
    this.socket?.close();
    this.capture?.disconnect();
    this.source?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    if (this.context && this.context.state !== "closed") await this.context.close();
    this.onEvent({ type: "stopped" });
  }
}
