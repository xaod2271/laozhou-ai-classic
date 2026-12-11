// A cue's end is measured on its clip's audio clock. Receiving text or elapsed
// wall time alone can never advance either the bubble or the phone transcript.
const segmenter = typeof Intl.Segmenter === "function"
  ? new Intl.Segmenter("zh", {granularity:"grapheme"}) : null;

function characters(text) {
  return segmenter ? Array.from(segmenter.segment(text), item => item.segment) : Array.from(text);
}

export class SpeechCaptions {
  constructor(bubble, output, writeHistory) {
    this.bubble = bubble;
    this.output = output;
    this.writeHistory = writeHistory;
    this.tracks = new Map();
    this.reset();
    // Reflow only the spoken prefix if the window, text area or font changes.
    this.reflow = () => {
      if (!this.bubble.hidden && this.bubble.dataset.state === "speaking") {
        this.pageStart = 0;
        this.paint();
      }
    };
    this.resize = new ResizeObserver(this.reflow);
    this.resize.observe(output);
    document.fonts?.addEventListener("loadingdone", this.reflow);
  }

  reset() {
    this.hide();
    this.index = null;
    this.consumed = 0;
    this.clock = 0;
    this.currentText = "";
    this.pastText = "";
    this.historyPrefix = "";
    this.spoken = "";
    this.pageStart = 0;
    this.writeHistory("");
  }

  thinking() {
    this.bubble.dataset.state = "thinking";
    this.output.textContent = "思考中。。。";
    this.bubble.hidden = false;
  }

  receive({index, cues}) {
    if (!Number.isInteger(index) || index < 1 || !Array.isArray(cues)) return;
    let track = this.tracks.get(index);
    if (!track) { track = []; this.tracks.set(index, track); }
    let end = track.at(-1)?.end ?? 0;
    for (const cue of cues) {
      if (!cue || !Number.isFinite(cue.end) || cue.end < end || !cue.text || typeof cue.text !== "string") continue;
      track.push(cue);
      end = cue.end;
    }
    if (this.index === index) this.advance(index, this.clock);
  }

  advance(index, seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return;
    const track = this.tracks.get(index) || [];
    const rewind = this.index !== index || seconds < this.clock;
    if (rewind) {
      this.index = index;
      this.consumed = 0;
      this.currentText = "";
    }
    this.clock = seconds;
    const before = this.consumed;
    while (this.consumed < track.length && track[this.consumed].end <= seconds) {
      this.currentText += track[this.consumed++].text;
    }
    if (rewind || before !== this.consumed) this.display();
  }

  display() {
    const text = this.pastText + this.currentText;
    this.writeHistory(this.historyPrefix + this.currentText);
    if (!text) {
      this.spoken = "";
      this.pageStart = 0;
      // Keep the same balloon mounted from thinking through the first audible word.
      this.bubble.dataset.state = "speaking";
      this.output.textContent = "";
      return;
    }
    const previousEnd = text.startsWith(this.spoken) ? this.spoken.length : 0;
    if (!previousEnd) this.pageStart = 0;
    this.spoken = text;
    this.bubble.dataset.state = "speaking";
    this.bubble.hidden = false;
    this.paint(previousEnd);
  }

  fits(value) {
    this.output.textContent = value;
    return this.output.scrollWidth <= this.output.clientWidth &&
      this.output.scrollHeight <= this.output.clientHeight;
  }

  paint(previousEnd = 0) {
    const output = this.output;
    if (!output.clientWidth || !output.clientHeight) { output.textContent = ""; return; }
    if (this.fits(this.spoken.slice(this.pageStart))) return;
    if (this.pageStart < previousEnd && previousEnd < this.spoken.length) {
      // Move the entire newly heard word to the next page. Filling the old page
      // with half that word and instantly replacing it would lose those letters.
      this.pageStart = previousEnd;
      if (this.fits(this.spoken.slice(previousEnd))) return;
    }
    const glyphs = characters(this.spoken.slice(this.pageStart));
    let offset = 0;
    // The browser itself measures Chinese punctuation, emoji and long Latin
    // words using the final font and wrapping rules, including browser zoom.
    while (offset < glyphs.length) {
      let low = 0, high = glyphs.length - offset;
      while (low < high) {
        const mid = Math.ceil((low + high) / 2);
        if (this.fits(glyphs.slice(offset, offset + mid).join(""))) low = mid;
        else high = mid - 1;
      }
      if (!low) { output.textContent = ""; return; }
      const page = glyphs.slice(offset, offset + low).join("");
      offset += low;
      if (offset === glyphs.length) { output.textContent = page; return; }
      this.pageStart += page.length;
    }
  }

  completeClip(index, seconds, transcript) {
    // Called after the media actually ended AND its full duration was checked.
    this.advance(index, seconds);
    if (transcript && transcript !== this.currentText && transcript.startsWith(this.currentText)) {
      this.currentText = transcript;
      this.display();
    }
    this.historyPrefix += transcript || this.currentText;
    this.pastText += this.currentText;
    this.writeHistory(this.historyPrefix);
    this.index = null;
    this.clock = 0;
    this.consumed = 0;
    this.currentText = "";
  }

  finish() {
    if (this.bubble.dataset.state === "thinking") { this.hide(); return; }
    if (this.bubble.hidden || this.dismiss !== undefined) return;
    // Reading time for the last, already-spoken page. This never reveals text.
    this.dismiss = setTimeout(() => this.hide(), 1800);
  }

  hide() {
    clearTimeout(this.dismiss);
    this.dismiss = undefined;
    this.bubble.hidden = true;
    this.output.textContent = "";
  }

  close() {
    this.hide();
    this.resize.disconnect();
    document.fonts?.removeEventListener("loadingdone", this.reflow);
  }
}
