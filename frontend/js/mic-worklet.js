// Average the input over each 16 kHz sample interval. The phase is carried across render blocks.
class PcmMicrophone extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.used = 0;
    this.total = 0;
    this.samples = [];
    this.port.onmessage = ({ data }) => {
      if (data === "flush") {
        this.emitSamples();
        this.port.postMessage("flushed");
      }
    };
  }

  emitSamples() {
    if (!this.samples.length) return;
    const pcm = Int16Array.from(this.samples);
    this.samples.length = 0;
    this.port.postMessage(pcm.buffer, [pcm.buffer]);
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (const value of channel) {
      let remaining = 1;
      while (remaining > 1e-8) {
        const weight = Math.min(remaining, this.ratio - this.used);
        this.total += value * weight;
        this.used += weight;
        remaining -= weight;
        if (this.used >= this.ratio - 1e-8) {
          const sample = Math.max(-1, Math.min(1, this.total / this.ratio));
          this.samples.push(Math.round(sample * (sample < 0 ? 32768 : 32767)));
          this.used = 0;
          this.total = 0;
          if (this.samples.length >= 1600) this.emitSamples();
        }
      }
    }
    return true;
  }
}

registerProcessor("pcm-microphone", PcmMicrophone);
