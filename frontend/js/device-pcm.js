// One utterance group. AudioContext time is the master clock for captions and mouth motion.
export class DevicePcm {
  constructor(context, rate, signal) {
    if (rate !== 24000) throw Error("设备配音采样率不符");
    this.context = context;
    this.rate = rate;
    this.pending = [];
    this.sources = new Map();
    this.samples = 0;
    this.heard = 0;
    this.endTime = 0;
    this.underruns = 0;
    this.gapSeconds = 0;
    this.signal = signal;
    this.abort = () => this.dispose();
    signal.addEventListener("abort", this.abort, {once:true});
  }

  append(base64) {
    if (this.closed || this.final) throw Error("配音已结束");
    const raw = atob(base64);
    if (!raw.length || raw.length % 2 || this.samples + raw.length / 2 > this.rate * 300) {
      throw Error("设备配音数据无效或过长");
    }
    const data = this.context.createBuffer(1, raw.length / 2, this.rate);
    const channel = data.getChannelData(0);
    for (let i = 0; i < channel.length; i++) {
      const sample = raw.charCodeAt(2*i) | (raw.charCodeAt(2*i+1) << 8);
      channel[i] = (sample >= 32768 ? sample - 65536 : sample) / 32768;
    }
    const chunk = {data, at:this.samples / this.rate};
    this.samples += data.length;
    if (this.analyser) this.schedule(chunk);
    else this.pending.push(chunk);
  }

  schedule({data, at}) {
    const node = this.context.createBufferSource();
    node.buffer = data;
    node.connect(this.analyser);
    // Buffer only on startup or after a real underrun. Adjacent chunks meet at the same sample.
    const now = this.context.currentTime;
    const start = this.endTime > now ? this.endTime : now + 0.09;
    if (this.endTime > 0 && this.endTime < now) {
      this.underruns++;
      this.gapSeconds += start - this.endTime;
    }
    this.endTime = start + data.duration;
    this.sources.set(node, {start, at, duration:data.duration});
    node.onended = () => {
      this.heard = Math.max(this.heard, at + data.duration);
      this.sources.delete(node);
      node.disconnect();
      this.checkDone();
    };
    node.start(start);
  }

  position() {
    let result = this.heard;
    const now = this.context.currentTime;
    for (const {start, at, duration} of this.sources.values()) {
      if (now < start) break;
      result = Math.max(result, at + Math.min(duration, now - start));
    }
    return result;
  }

  // The server can finish one group and send the next while it is still audible.
  // Queue the next group on the same output bus at the predecessor's last sample.
  prepare(bus, earliest = 0) {
    if (this.closed || this.analyser) return;
    this.analyser = bus;
    this.endTime = earliest;
    for (const chunk of this.pending) this.schedule(chunk);
    this.pending.length = 0;
  }

  play(onTick, bind) {
    if (this.closed || this.signal.aborted) throw new DOMException("已打断", "AbortError");
    if (this.context.state !== "running") throw new DOMException("点击启用声音", "NotAllowedError");
    return new Promise((resolve, reject) => {
      this.resolve = resolve;
      this.reject = reject;
      if (!this.analyser) {
        const bus = this.context.createAnalyser();
        bus.connect(this.context.destination);
        this.ownsBus = true;
        this.prepare(bus);
      }
      bind(this.analyser);
      this.timer = setInterval(() => onTick(this.position()), 40);
      this.checkDone();
    });
  }

  finish() { this.final = true; this.checkDone(); }

  checkDone() {
    if (!this.final || !this.resolve || this.pending.length || this.sources.size) return;
    this.resolve(this.heard);
    this.dispose();
  }

  dispose() {
    if (this.closed) return;
    this.closed = true;
    this.signal.removeEventListener("abort", this.abort);
    clearInterval(this.timer);
    for (const node of this.sources.keys()) {
      node.onended = null;
      try { node.stop(); } catch {}
      node.disconnect();
    }
    this.sources.clear();
    this.pending.length = 0;
    if (this.ownsBus) this.analyser?.disconnect();
    this.reject?.(new DOMException("已打断", "AbortError"));
    this.resolve = this.reject = null;
  }
}
