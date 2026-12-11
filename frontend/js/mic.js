// PCM is kept in memory only for the duration of one utterance.
function wavFromPcm(chunks) {
  const bytes = chunks.reduce((sum, part) => sum + part.byteLength, 0);
  const header = new ArrayBuffer(44);
  const fields = new DataView(header);
  function label(at, text) {
    for (let i = 0; i < text.length; i++) fields.setUint8(at + i, text.charCodeAt(i));
  }
  label(0, "RIFF");
  fields.setUint32(4, 36 + bytes, true);
  label(8, "WAVE");
  label(12, "fmt ");
  fields.setUint32(16, 16, true);
  fields.setUint16(20, 1, true);
  fields.setUint16(22, 1, true);
  fields.setUint32(24, 16000, true);
  fields.setUint32(28, 32000, true);
  fields.setUint16(32, 2, true);
  fields.setUint16(34, 16, true);
  label(36, "data");
  fields.setUint32(40, bytes, true);
  return new Blob([header, ...chunks], { type: "audio/wav" });
}

// A valid, silent PCM clip lets the avatar create its AudioContext inside the Send/Mic gesture.
export function silentWav() {
  const samples = new Int16Array(160);
  // Blob.arrayBuffer() is asynchronous. Build these bytes before the gesture in chat-ui.js.
  return wavFromPcm([samples.buffer]).arrayBuffer();
}

export class VoiceInput {
  constructor({ onState, onPartial, onResult, onError, continuous = false, playbackActive = () => false, onSpeechStart = () => {} }) {
    Object.assign(this, { onState, onPartial, onResult, onError, continuous, playbackActive, onSpeechStart });
    this.phase = "starting";
    this.cancelRequest = new AbortController();
    this.resetUtterance();
  }

  resetUtterance() {
    this.wsReady = this.captureEnded = this.sentFinish = false;
    this.confirmation = this.sentConfirmation = this.lastVoiceAt = undefined;
    this.lastVoiceMs = 0;
    this.draftId = undefined;
    this.chunks = [];
    this.preroll = [];
    this.sent = 0;
    this.elapsed = 0;
    this.quiet = 0;
    this.loud = 0;
    this.hasSpeech = false;
    this.audioMs = 0;
    this.confirmedEndMs = null;
    this.finalText = new Promise(resolve => { this.resolveFinal = resolve; });
  }

  async start() {
    try {
      if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
        throw new Error("请从本机 localhost 或 HTTPS 页面打开，以使用麦克风");
      }
      // Ask for both immediately while a user gesture is active.
      this.context = new AudioContext();
      this.context.resume().catch(() => {});
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }
      });
      if (this.phase !== "starting") {
        for (const track of stream.getTracks()) track.stop();
        return;
      }
      this.stream = stream;
      for (const track of stream.getAudioTracks()) {
        track.addEventListener("ended", () => {
          if (this.phase !== "cancelled") { this.cancel(); this.onError("麦克风已断开，请重新连接后开启收音。"); }
        }, {once:true});
      }
      await this.context.audioWorklet.addModule("/mic-worklet.js");
      if (this.phase !== "starting") return;
      this.aec = stream.getAudioTracks()[0]?.getSettings?.().echoCancellation === true;
      if (!this.continuous) this.openSocket();
      this.source = this.context.createMediaStreamSource(stream);
      this.node = new AudioWorkletNode(this.context, "pcm-microphone", { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
      this.node.port.onmessage = ({data}) => {
        if (data === "flushed") this.resolveFlush?.();
        else this.handlePcm(data);
      };
      // Worklet output is zero. Connecting it keeps processing active without monitoring the mic.
      this.source.connect(this.node).connect(this.context.destination);
      this.phase = "listening";
      this.onState("listening");
      this.inputWatchdog = setTimeout(() => {
        if (this.phase === "listening" && this.elapsed === 0) {
          this.cancel();
          this.onError("没有收到麦克风音频，请检查系统输入设备后重试。");
        }
      }, 9500);
    } catch (error) {
      if (this.phase === "cancelled") return;
      this.cancel();
      this.onError(error.name === "NotAllowedError" ? "麦克风权限被拒绝，请在浏览器地址栏允许后重试，或直接打字。" : error.message);
    }
  }

  openSocket() {
    try {
      const url = new URL("/api/transcribe/live", location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      const ws = new WebSocket(url);
      this.socket = ws;
      ws.onmessage = ({data}) => {
        if (this.phase === "cancelled" || this.socket !== ws) return;
        try {
          const event = JSON.parse(data);
          if (event.type === "ready") {
            this.wsReady = true;
            this.flushSocket();
          } else if (event.type === "partial") {
            const text = event.text || "";
            // Only a closed question or exclamation confirmed by live ASR can
            // shorten the pause. A changing hypothesis never submits the turn.
            this.confirmedEndMs = Number.isFinite(event.segment_end_ms) &&
              /[？?！!][”’」』"]?\s*$/.test(text) ? event.segment_end_ms : null;
            this.confirmation = typeof event.confirmation === "string" && Number.isFinite(event.segment_end_ms)
              ? { key: event.confirmation, endMs: event.segment_end_ms } : null;
            this.onPartial(text);
            if (this.captureEnded && this.sentFinish && this.confirmation) this.confirmFinish();
          } else if (event.type === "final") {
            if (event.confirmed_endpoint) globalThis.performance?.mark("zhou:voice-confirmed-final");
            this.draftId = event.draft_id;
            this.resolveFinal(event.text?.trim() || "");
          } else if (event.type === "error") {
            this.resolveFinal(null);
            ws.close();
          }
        } catch { this.resolveFinal(null); }
      };
      ws.onerror = ws.onclose = () => { if (this.socket === ws) this.resolveFinal(null); };
    } catch { this.resolveFinal(null); }
  }

  finishEvidence() {
    const ack = this.confirmation;
    const last = Math.round(this.lastVoiceMs * 16);
    if (!ack || !Number.isSafeInteger(last) || last <= 0 || this.quiet < 0.69 || ack.endMs * 16 < last) return {};
    return { confirmation: ack.key, captured_samples: Math.round(this.audioMs * 16), last_voiced_sample: last };
  }

  confirmFinish() {
    const proof = this.finishEvidence();
    if (!proof.confirmation || proof.confirmation === this.sentConfirmation || this.socket?.readyState !== WebSocket.OPEN) return;
    this.sentConfirmation = proof.confirmation;
    this.socket.send(JSON.stringify({ type: "confirm_finish", ...proof }));
  }

  flushSocket() {
    if (!this.wsReady || this.socket?.readyState !== WebSocket.OPEN) return;
    try {
      while (this.sent < this.chunks.length) this.socket.send(this.chunks[this.sent++]);
      if (this.captureEnded && !this.sentFinish) {
        const proof = this.finishEvidence();
        this.socket.send(JSON.stringify({ type: "finish", ...proof }));
        this.sentConfirmation = proof.confirmation;
        this.sentFinish = true;
      }
    } catch { this.resolveFinal(null); }
  }

  handlePcm(buffer) {
    if (this.phase !== "listening" && this.phase !== "finishing") return;
    clearTimeout(this.inputWatchdog);
    const pcm = new Int16Array(buffer);
    let energy = 0;
    for (const n of pcm) energy += (n / 32768) ** 2;
    const rms = Math.sqrt(energy / pcm.length);
    const seconds = pcm.length / 16000;
    // Chromium applies acoustic echo cancellation before this worklet. In its absence,
    // suppress automatic interruption during playback instead of transcribing the device.
    const duringOutput = this.continuous && !this.hasSpeech && this.playbackActive();
    if (duringOutput && !this.aec) {
      this.preroll.length = 0;
      this.loud = 0;
      this.elapsed += seconds;
      return;
    }
    const threshold = duringOutput ? 0.032 : (this.continuous ? Math.max(0.012, (this.noise || 0) * 3) : 0.012);
    const voiced = rms > threshold;
    if (this.continuous && !duringOutput && !voiced && !this.hasSpeech) {
      this.noise = (this.noise || 0) * 0.96 + rms * 0.04;
    }
    this.elapsed += seconds;
    this.quiet = voiced ? 0 : this.quiet + seconds;
    this.loud = voiced ? this.loud + seconds : 0;
    if (this.hasSpeech) {
      this.chunks.push(buffer);
      this.audioMs += seconds * 1000;
    } else {
      this.preroll.push(buffer);
      if (this.preroll.length > 5) this.preroll.shift();
      if (this.loud >= (duringOutput ? 0.30 : 0.18) || (!this.continuous && rms > 0.04)) {
        this.hasSpeech = true;
        this.onSpeechStart();
        if (this.phase === "cancelled") return;
        if (this.continuous) this.openSocket();
        this.chunks.push(...this.preroll);
        this.audioMs = this.preroll.reduce((n, part) => n + part.byteLength / 32, 0);
        this.preroll = [];
      }
    }
    if (voiced && this.hasSpeech) {
      this.lastVoiceMs = this.audioMs;
      this.lastVoiceAt = globalThis.performance?.now();
      this.confirmedEndMs = null;
      this.confirmation = null;
    }
    const end = this.confirmedEndMs;
    const confirmed = end !== null && end >= this.lastVoiceMs - 100 && end <= this.audioMs + 100;
    this.flushSocket();
    if (this.phase === "listening" && ((this.hasSpeech && this.quiet >= (confirmed ? 0.7 : 1.15)) ||
        (!this.continuous && (!this.hasSpeech && this.elapsed >= 8 || this.elapsed >= 60)) || this.audioMs >= 60000)) {
      void this.finish();
    }
  }

  async finish() {
    if (this.phase !== "listening") return;
    this.phase = "finishing";
    if (this.lastVoiceAt !== undefined) performance.mark("zhou:voice-end", {startTime:this.lastVoiceAt});
    this.onState("transcribing");
    let flushTimer;
    await new Promise(resolve => {
      this.resolveFlush = resolve;
      flushTimer = setTimeout(resolve, 180);
      this.node.port.postMessage("flush");
    });
    clearTimeout(flushTimer);
    if (this.phase === "cancelled") return;
    this.phase = "transcribing";
    // Keep the same input track and WebRTC processing graph between turns. Reopening it
    // each time discards the echo canceller's adaptation to the room and USB speaker.
    if (!this.continuous) this.releaseMedia();
    let reuse = false;
    try {
      let text = "";
      if (this.hasSpeech) {
        this.captureEnded = true;
        this.flushSocket();
        let timer;
        const timeout = new Promise(resolve => { timer = setTimeout(() => resolve(null), this.wsReady ? 8000 : 2200); });
        try { text = await Promise.race([this.finalText, timeout]); } finally { clearTimeout(timer); }
        if (this.phase === "cancelled") return;
        this.closeSocket();
        if (text === null) {
          this.draftId = undefined;
          const response = await fetch("/api/transcribe", {
            method: "POST", headers: {"Content-Type": "audio/wav"},
            body: wavFromPcm(this.chunks), signal: this.cancelRequest.signal
          });
          const data = await response.json();
          if (!response.ok) throw new Error(data.detail || "语音识别失败，请重试。");
          text = data.text?.trim() || "";
        }
      }
      if (this.phase !== "cancelled") {
        if (text) globalThis.performance?.mark("zhou:voice-final");
        reuse = this.continuous;
        this.onResult(text, this.draftId, this.lastVoiceAt);
      }
    } catch (error) {
      if (this.phase !== "cancelled") this.onError(error.message);
    } finally {
      if (reuse && this.phase !== "cancelled") {
        this.closeSocket();
        this.resetUtterance();
        this.phase = "listening";
        this.onState("listening");
      } else this.cancel();
    }
  }

  closeSocket() {
    const ws = this.socket;
    this.socket = null;
    if (ws && ws.readyState < WebSocket.CLOSING) ws.close();
    this.resolveFinal(null);
  }

  releaseMedia() {
    clearTimeout(this.inputWatchdog);
    this.source?.disconnect();
    this.node?.disconnect();
    for (const track of this.stream?.getTracks() || []) track.stop();
    this.stream = null;
    this.source = this.node = null;
    if (this.context && this.context.state !== "closed") void this.context.close().catch(() => {});
    this.context = null;
  }

  cancel() {
    if (this.phase === "cancelled") return;
    this.phase = "cancelled";
    this.resolveFlush?.();
    this.closeSocket();
    this.cancelRequest.abort();
    this.releaseMedia();
    this.chunks.length = this.preroll.length = 0;
  }
}
