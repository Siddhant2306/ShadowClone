/* Runs on the audio render thread. Streams fixed-size PCM16 frames, never WAV blobs. */
class PCMCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.enabled = false;
    this.frameSamples = 512;
    this.frame = new Int16Array(this.frameSamples);
    this.offset = 0;
    this.speechSamples = 0;
    this.silenceSamples = 0;
    this.speaking = false;
    this.pauseThresholdSamples = sampleRate * 0.35;
    this.startThresholdSamples = sampleRate * 0.04;
    this.port.onmessage = ({ data }) => {
      let configured = false;
      if (Number.isInteger(data.frameSamples) && data.frameSamples >= 128 && data.frameSamples <= 2048) {
        this.frameSamples = data.frameSamples;
        this.frame = new Int16Array(this.frameSamples);
        this.offset = 0;
        configured = true;
      }
      if (Number.isFinite(data.naturalPauseMs)) {
        this.pauseThresholdSamples =
          sampleRate * Math.max(150, Math.min(1500, data.naturalPauseMs)) / 1000;
        configured = true;
      }
      if (Number.isFinite(data.speechStartMs)) {
        this.startThresholdSamples =
          sampleRate * Math.max(40, Math.min(300, data.speechStartMs)) / 1000;
        configured = true;
      }
      if (configured) return;
      this.enabled = data.enabled === true;
      this.offset = this.speechSamples = this.silenceSamples = 0;
      this.speaking = false;
    };
  }
  process(inputs) {
    const channels = inputs[0];
    if (!this.enabled || !channels?.length) return true;
    const samples = channels[0];
    let energy = 0;
    for (let i = 0; i < samples.length; i++) {
      let sample = 0;
      for (const channel of channels) sample += channel[i] / channels.length;
      energy += sample * sample;
      sample = Math.max(-1, Math.min(1, sample));
      this.frame[this.offset++] = sample < 0 ? sample * 32768 : sample * 32767;
      if (this.offset === this.frameSamples) {
        this.port.postMessage({ type: "pcm", buffer: this.frame.buffer }, [
          this.frame.buffer,
        ]);
        this.frame = new Int16Array(512);
        this.offset = 0;
      }
    }
    if (Math.sqrt(energy / samples.length) > 0.025) {
      this.speechSamples += samples.length;
      this.silenceSamples = 0;
      if (!this.speaking && this.speechSamples >= this.startThresholdSamples) {
        this.speaking = true;
        this.port.postMessage({ type: "speech_start" });
      }
    } else {
      this.silenceSamples += samples.length;
      if (
        this.speaking &&
        this.silenceSamples >= this.pauseThresholdSamples
      ) {
        this.speaking = false;
        this.speechSamples = 0;
        this.port.postMessage({ type: "speech_pause" });
      }
    }
    return true;
  }
}
registerProcessor("pcm-capture", PCMCapture);
