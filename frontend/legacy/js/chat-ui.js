import { SpeechCaptions } from "/captions.js";
import { localLiveVideo } from "/local-mse.js";
import { VoiceInput, silentWav } from "/mic.js";

const form = document.querySelector("#chat-form");
const input = document.querySelector("#message");
const send = document.querySelector("#send");
const mic = document.querySelector("#mic");
const speakButton = document.querySelector("#speak-reply");
const status = document.querySelector("#status");
const player = document.querySelector("#player");
const history = document.querySelector("#history");
const avatarStatus = document.querySelector("#avatar-status");
const bubble = document.querySelector("#speech-bubble");
const bubbleText = document.querySelector("#bubble-text");
const rows = new Map();
const pendingProgress = new Map();
const historyChannel = window.BroadcastChannel ? new BroadcastChannel("zhou-history") : null;
let historyVersion = 0;

const idle = document.querySelector("#idle");
const videoLayers = [...document.querySelectorAll("#avatar .speech")];
const composite = document.querySelector("#speech-composite");
let regionView;
void import("/roi-view.js").then(({createRegionView}) => {
  regionView = createRegionView(composite);
  regionView?.prime();
}).catch(() => {});
let enabledAudio = false;
let current = null;
let recording = null;
let notice = "";
let silentSource;
let mediaPrimed = false;

silentWav().then(bytes => { silentSource = URL.createObjectURL(new Blob([bytes], {type:"audio/wav"})); });
idle.addEventListener("error", () => { avatarStatus.textContent = "倾听视频暂时无法加载。"; });
idle.addEventListener("playing", () => { avatarStatus.textContent = ""; });

function enableAudio() {
  enabledAudio = true;
  void idle.play().catch(() => {});
  if (mediaPrimed || !silentSource) return;
  mediaPrimed = true;
  // Prime the same media elements that will play the server's answer after this gesture.
  for (const node of [...videoLayers, player]) {
    if (node.hasAttribute("src")) continue;
    node.src = silentSource;
    node.muted = false;
    void node.play().then(() => {
      if (node.getAttribute("src") === silentSource) node.pause();
    }).catch(() => {});
  }
}

function showVideo(node) {
  for (const layer of videoLayers) layer.classList.toggle("on-air", layer === node);
  composite?.classList.toggle("on-air", !!node?.classList.contains("roi-source"));
  if (!node) regionView?.prime();
  if (node) idle.pause();
  else if (idle.paused) void idle.play().catch(() => {});
}

function stopMedia() {
  showVideo(null);
  for (const node of [...videoLayers, player]) {
    node.muted = true;
    node.pause();
    node.removeAttribute("src");
    node.load();
  }
  player.hidden = true;
}

function controls() {
  const t = current;
  const recordingState = recording?.phase;
  const hasClip = !!t?.clips.length;
  mic.setAttribute("aria-pressed", String(!!recording));
  mic.textContent = recordingState === "starting" ? "取消录音" :
    recordingState === "listening" ? "说完了" : recordingState === "transcribing" ? "取消识别" :
    (t && (t.reading || t.playing || t.heard < t.sentences.length) ? "点麦克风插话" : "麦克风");
  input.readOnly = !!recording;
  send.disabled = !!recording;
  speakButton.hidden = !!recording || !hasClip || !!t?.mediaFailed;
  speakButton.disabled = !!t && (t.playing || (t.reading && t.cursor >= t.clips.length));
  speakButton.textContent = t?.cursor === t?.clips.length && !t?.reading ? "重播这段回复" : "播放回复";

  let message = "";
  if (recordingState === "starting") message = "正在打开麦克风…";
  else if (recordingState === "listening") message = "正在听，停顿后自动发送，也可以点“说完了”。";
  else if (recordingState === "transcribing") message = "正在确认识别文字…";
  else if (notice) message = notice;
  else if (t?.error) message = t.error;
  else if (t?.nativePrompt) message = t.nativePrompt;
  else if (hasClip && t.cursor < t.clips.length && !enabledAudio) message = "配音已就绪，点“播放回复”。";
  status.textContent = message;
}

function addRow(id, question, answer, day, source, target = history) {
  if (rows.has(id)) return rows.get(id);
  const article = document.createElement("article");
  article.className = "turn";
  article.dataset.turnId = id;
  const author = document.createElement("span");
  author.className = "label";
  author.textContent = source === "voice" ? "你 · 语音" : "你";
  const ask = document.createElement("p");
  ask.textContent = question;
  const speaker = document.createElement("span");
  speaker.className = "label";
  speaker.textContent = "老周";
  const reply = document.createElement("p");
  reply.textContent = answer;
  const meta = document.createElement("small");
  meta.className = "meta";
  meta.textContent = day || "";
  article.append(author, ask, speaker, reply, meta);
  target.append(article);
  const row = {article, reply, meta, day};
  rows.set(id, row);
  return row;
}

function annotate(row, state, heard = 0, playedMs = 0) {
  const progress = playedMs > 0 ? "，已播放 " + (playedMs / 1000).toFixed(1) + " 秒" : heard ? "，已播完 " + heard + " 句" : "";
  const extra = state === "interrupted" ? "已打断" + progress :
    state === "failed" ? "回复中断" : state === "streaming" ? "生成中" : "";
  row.meta.textContent = [row.day, extra].filter(Boolean).join(" · ");
}
function atBottom() {
  return history.scrollHeight - history.clientHeight - history.scrollTop < 40;
}
function scrollEnd() { history.scrollTop = history.scrollHeight; }

async function restoreHistory() {
  const version = ++historyVersion;
  try {
    const response = await fetch("/api/history", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const {turns} = await response.json();
    if (version !== historyVersion) return;
    const past = document.createDocumentFragment();
    for (const turn of turns) {
      if (rows.has(turn.id)) continue;
      const answer = turn.status === "completed" ? turn.answer : turn.heard_answer || "";
      const row = addRow(turn.id, turn.question, answer, turn.day, turn.source, past);
      annotate(row, turn.status, turn.heard, turn.played_ms);
    }
    history.prepend(past);
    if (!current) scrollEnd();
  } catch {
    if (version === historyVersion && !current) { notice = "暂时无法读取本机对话记录。"; controls(); }
  }
}
window.addEventListener("zhou:history-deleted", ({detail}) => {
  const ids = detail?.ids;
  if (!Array.isArray(ids) || !ids.length || !ids.every(id => typeof id === "string")) return;
  for (const id of ids) {
    const progress = pendingProgress.get(id);
    pendingProgress.delete(id);
    progress?.controller?.abort();
    if (current?.id === id) interruptCurrent({deleted:true});
    rows.get(id)?.article.remove();
    rows.delete(id);
  }
  if (!detail.remote) historyChannel?.postMessage(ids);
  // Earlier history requests may still hold a snapshot from before the deletion.
  // Refill the phone's recent window from the committed database snapshot.
  void restoreHistory();
});
historyChannel?.addEventListener("message", ({data}) => {
  window.dispatchEvent(new CustomEvent("zhou:history-deleted", {detail:{ids:data, remote:true}}));
});
void restoreHistory();

async function* readEvents(response) {
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "请求失败（HTTP " + response.status + "）");
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let rest = "";
  try {
    while (true) {
      const {value = "", done} = await reader.read();
      const lines = (rest + value).split("\n");
      rest = lines.pop();
      for (const line of lines) if (line.trim()) yield JSON.parse(line);
      if (done) {
        if (rest.trim()) yield JSON.parse(rest);
        return;
      }
    }
  } finally {
    try { await reader.cancel(); } finally { reader.releaseLock(); }
  }
}

function recordProgress(t, interrupted) {
  let item = pendingProgress.get(t.id);
  if (!item) {
    item = {id: t.id, heard: 0, playedMs: 0, interrupted: false, sending: null};
    pendingProgress.set(t.id, item);
  }
  item.heard = Math.max(item.heard, t.heard);
  item.playedMs = Math.max(item.playedMs, t.playedMs);
  item.interrupted ||= interrupted;
  return item;
}
function sync(item) {
  if (item.sending) return item.sending;
  item.controller = new AbortController();
  item.sending = (async () => {
    while (pendingProgress.get(item.id) === item) {
      const {heard, playedMs, interrupted} = item;
      const timer = setTimeout(() => item.controller.abort(), 3500);
      try {
        const response = await fetch("/api/turns/" + item.id + "/progress", {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({heard, played_ms:playedMs, interrupted}), signal:item.controller.signal
        });
        if (!response.ok) throw new Error("播放进度未保存");
      } finally {
        clearTimeout(timer);
      }
      if (heard === item.heard && playedMs === item.playedMs && interrupted === item.interrupted) {
        pendingProgress.delete(item.id);
        return;
      }
    }
  })().catch(error => {
    // Deleting an older turn can cancel its pending progress while a new turn
    // waits for it. That deliberate cancellation should let the new turn start.
    if (pendingProgress.get(item.id) === item) throw error;
  }).finally(() => { item.sending = null; item.controller = null; });
  return item.sending;
}

function interruptCurrent({unloading = false, deleted = false} = {}) {
  const t = current;
  if (!t) return;
  t.samplePosition?.();
  current = null; // Invalidate late chunks and interrupted speak() completions synchronously.
  t.captions.close();
  closeMetadata(t);
  t.controller.abort();
  stopMedia();
  for (const clip of t.clips) {
    if (clip.blobUrl) URL.revokeObjectURL(clip.blobUrl);
    if (clip.audioBlob) URL.revokeObjectURL(clip.audioBlob);
  }

  if (!deleted && t.started && (t.reading || t.heard < t.sentences.length)) {
    const item = recordProgress(t, true);
    annotate(t.row, "interrupted", t.heard, t.playedMs);
    if (!unloading) void sync(item).catch(() => {});
  }
  controls();
}

function markHeard(t, clip, seconds) {
  t.captions.completeClip(clip.index, seconds, t.sentences.slice(clip.index - 1, clip.through).join(""));
  t.cursor++;
  t.offsetMs += Math.round(1000 * seconds);
  t.playedMs = Math.max(t.playedMs, t.offsetMs);
  if (clip.through > t.heard) {
    t.heard = clip.through;
    void sync(recordProgress(t, false)).catch(() => {});
  }
}

function prepareVideos(t) {
  // Keep the last frame on screen. Only the hidden decoder may be assigned a new source.
  const reserved = new Set();
  const upcoming = [...t.clips.slice(t.cursor, t.cursor + 2), ...t.preloads.values()].slice(0, 2);
  for (const clip of upcoming) {
    if (!clip.videoSrc) continue;
    const node = videoLayers.find(layer => !reserved.has(layer) && layer.getAttribute("src") === clip.videoSrc)
      || videoLayers.find(layer => !reserved.has(layer) && !layer.classList.contains("on-air"));
    if (!node) continue;
    clip.node = node;
    reserved.add(node);
    node.classList.toggle("roi-source", !!clip.region);
    if (node.getAttribute("src") === clip.videoSrc) continue;
    node.muted = true;
    node.pause();
    clip.livePlayer?.attach(node);
    node.src = clip.videoSrc;
    node.load();
  }
}

function playMedia(t, node, clip, region = null) {
  return new Promise((resolve, reject) => {
    const signal = t.controller.signal;
    if (signal.aborted) {
      reject(new DOMException("已打断", "AbortError"));
      return;
    }
    const isVideo = node !== player;
    let lastMovement = performance.now();
    let playedUntil = 0;
    let watchdog;
    let frameCallback, captionFrame, stopped = false, revealed = false;
    const stopCaptions = () => { cancelAnimationFrame(captionFrame); };
    const followCaptions = () => {
      stopCaptions();
      if (stopped || current !== t || node.muted || node.paused || node.seeking) return;
      t.captions.advance(clip.index, node.currentTime);
      captionFrame = requestAnimationFrame(followCaptions);
    };
    const updatePosition = () => {
      if (node.currentTime > playedUntil + 0.02) {
        playedUntil = node.currentTime;
        lastMovement = performance.now();
      }
      t.playedMs = Math.max(t.playedMs, t.offsetMs + Math.round(playedUntil * 1000));
    };
    t.samplePosition = updatePosition;
    const cleanup = () => {
      stopped = true;
      clearInterval(watchdog);
      stopCaptions();
      node.removeEventListener("playing", followCaptions);
      node.removeEventListener("waiting", stopCaptions);
      node.removeEventListener("seeked", followCaptions);
      node.removeEventListener("pause", stopCaptions);
      if (frameCallback != null) node.cancelVideoFrameCallback(frameCallback);
      t.samplePosition = null;
      node.removeEventListener("timeupdate", updatePosition);
      node.removeEventListener("playing", started);
      node.removeEventListener("ended", ended);
      node.removeEventListener("error", failed);
      signal.removeEventListener("abort", aborted);
    };
    const reveal = () => {
      if (revealed) return;
      revealed = true;
      showVideo(node);
      if (!t.frameMarked) {
        t.frameMarked = true;
        performance.mark("zhou:first-speaking-frame", {detail:{turn_id:t.id, index:t.cursor + 1}});
      }
      prepareVideos(t);
      controls();
    };
    const present = async (_, meta) => {
      if (current !== t || stopped || !isVideo) return;
      try {
        if (region) {
          if (node.videoWidth !== region.width || node.videoHeight !== region.height) throw new Error("口型图像尺寸不符");
          if (!regionView.paint(node, region, meta.mediaTime)) {
            // On a seek or missed prefetch, stop the soundtrack and retain that exact decoded crop.
            node.pause();
            const held = document.createElement("canvas");
            held.width = node.videoWidth;
            held.height = node.videoHeight;
            held.getContext("2d").drawImage(node, 0, 0);
            await regionView.recover(region, meta.mediaTime, signal);
            if (current !== t || stopped) return;
            if (!regionView.paint(held, region, meta.mediaTime)) throw new Error("高清人物画面暂时无法继续");
            await node.play();
            if (current !== t || stopped) return;
          }
        }
        reveal();
        if (region) frameCallback = node.requestVideoFrameCallback(present);
      } catch (error) {
        if (!stopped) { node.pause(); fail(error); }
      }
    };
    const started = () => {
      if (current !== t || !isVideo) return;
      if (node.requestVideoFrameCallback) frameCallback = node.requestVideoFrameCallback(present);
      else void present();
    };
    const ended = () => {
      updatePosition();
      playedUntil = Math.max(playedUntil, node.currentTime || 0);
      cleanup();
      resolve(playedUntil);
    };
    const fail = error => { cleanup(); reject(error); };
    const failed = () => {
      const error = new Error(isVideo ? "视频未能继续播放" : "配音未能播放");
      error.playedUntil = playedUntil;
      fail(error);
    };
    const aborted = () => fail(new DOMException("已打断", "AbortError"));
    node.addEventListener("playing", followCaptions);
    node.addEventListener("waiting", stopCaptions);
    node.addEventListener("seeked", followCaptions);
    node.addEventListener("pause", stopCaptions);
    node.addEventListener("playing", started, {once:true});
    node.addEventListener("ended", ended, {once:true});
    node.addEventListener("error", failed, {once:true});
    signal.addEventListener("abort", aborted, {once:true});
    if (node.error) { failed(); return; }
    if (node.ended) node.currentTime = 0;
    if (isVideo) {
      // A broken chunked transfer can leave the browser retrying indefinitely.
      node.addEventListener("timeupdate", updatePosition);
      watchdog = setInterval(() => {
        updatePosition();
        const maxWait = playedUntil > 0 ? 8000 : 12000;
        if (performance.now() - lastMovement >= maxWait) failed();
      }, 500);
    }
    node.muted = false;
    node.play().catch(fail);
  });
}

// Seek while paused and muted. Some browsers otherwise start a remote WAV at zero
// while its initial range/metadata request is outstanding.
function seekAudio(t, node, from) {
  return new Promise((resolve, reject) => {
    const signal = t.controller.signal;
    const cleanup = () => {
      clearTimeout(timer);
      node.removeEventListener("loadedmetadata", seek);
      node.removeEventListener("seeked", check);
      node.removeEventListener("error", failed);
      signal.removeEventListener("abort", aborted);
    };
    const finish = error => { cleanup(); if (error) reject(error); else resolve(); };
    const check = () => {
      if (!node.seeking && Math.abs(node.currentTime - from) < 0.14) finish();
    };
    const seek = () => {
      try { node.currentTime = from; } catch { failed(); }
    };
    const failed = () => finish(new Error("原始配音无法从断点继续播放"));
    const aborted = () => finish(new DOMException("已打断", "AbortError"));
    const timer = setTimeout(failed, 7000);
    if (signal.aborted) { aborted(); return; }
    node.muted = true;
    node.pause();
    node.addEventListener("loadedmetadata", seek, {once:true});
    node.addEventListener("seeked", check);
    node.addEventListener("error", failed);
    signal.addEventListener("abort", aborted, {once:true});
    if (node.readyState >= 1) seek();
  });
}

// Playback may start before the provider has produced the last PCM sample.
// Its completion and sentence count become authoritative together in audio_meta.
function metadataFor(t, index) {
  let slot = t.metadata.get(index);
  if (!slot) {
    let settle;
    const ready = new Promise(resolve => { settle = resolve; });
    slot = {ready, settle, final:null};
    t.metadata.set(index, slot);
  }
  return slot;
}

function receiveMetadata(t, event) {
  if (!Number.isInteger(event.index) || event.index < 1 ||
      !Number.isInteger(event.through) || event.through < event.index ||
      !Number.isFinite(event.duration) || event.duration <= 0) {
    throw new Error("收到的配音时长或范围无效");
  }
  const slot = metadataFor(t, event.index);
  if (slot.final) {
    if (slot.final.through !== event.through || slot.final.duration !== event.duration) {
      throw new Error("配音完成信息不一致");
    }
    return;
  }
  slot.final = {through:event.through, duration:event.duration};
  slot.settle(slot.final);
}

function closeMetadata(t) {
  for (const slot of t.metadata.values()) {
    if (!slot.final) slot.settle(null);
  }
}

async function confirmTiming(t, clip) {
  if (!clip.metadata) return;
  const final = clip.metadata.final || await clip.metadata.ready;
  if (current !== t || !final) throw new Error("本轮配音未能完整生成");
  clip.duration = final.duration;
  clip.through = final.through;
}

function checkPlaybackEnd(clip, seconds, tolerance) {
  if (clip.duration && (!(seconds > 0) || seconds + tolerance < clip.duration)) {
    throw new Error("回复播放提前结束");
  }
}

async function playClip(t, clip) {
  if (clip.videoSrc) {
    prepareVideos(t);
    const node = clip.node;
    try {
      if (clip.livePlayer?.failed) throw new Error("视频解码器未能启动");
      if (clip.region) {
        if (!regionView) throw new Error("高清人物画面无法读取");
        await regionView.prepare(clip.region);
        if (current !== t) throw new DOMException("已打断", "AbortError");
      }
      const seconds = await playMedia(t, node, clip, clip.region);
      // An incomplete fMP4 transfer can emit "ended" instead of a decoder error.
      // Compare the actual playback position with the entire TTS utterance.
      await confirmTiming(t, clip);
      checkPlaybackEnd(clip, seconds, 0.10);
      return seconds;
    } catch (error) {
      if (t.controller.signal.aborted || t.mediaFailed || error.name === "NotAllowedError") throw error;
      clip.resumeAt = Math.max(clip.resumeAt, node.currentTime || 0, error.playedUntil || 0);
      node.muted = true;
      node.pause();
      if (!node.classList.contains("on-air")) {
        node.removeAttribute("src");
        node.load();
      }
      if (clip.livePlayer) {
        const retryVideo = clip.resumeAt === 0 && !node.classList.contains("on-air");
        clip.livePlayer.dispose();
        clip.livePlayer = null;
        if (retryVideo) {
          clip.videoSrc = clip.rawVideo;
          return playClip(t, clip);
        }
      }
      clip.videoSrc = "";
      clip.videoError = "口型视频无法播放，改用配音。";
    }
  }
  t.nativePrompt = clip.videoError || "正在播放配音。";
  try {
    // A live reply’s local WAV becomes seekable after its PCM is complete.
    await confirmTiming(t, clip);
    if (clip.resumeAt > 0 && !clip.audioBlob) {
      // Signed audio hosts may not support range seeking. A local Blob is seekable.
      try {
        const response = await fetch(clip.url, {signal:t.controller.signal});
        if (!response.ok) throw new Error();
        const blob = await response.blob();
        if (t.controller.signal.aborted) return;
        clip.audioBlob = URL.createObjectURL(blob);
      } catch (error) {
        if (t.controller.signal.aborted) throw error;
      }
    }
    player.src = clip.audioBlob || clip.url;
    if (clip.resumeAt > 0) await seekAudio(t, player, clip.resumeAt);
    if (current !== t) return;
    player.hidden = false;
    controls();
    const seconds = await playMedia(t, player, clip);
    checkPlaybackEnd(clip, seconds, 0.025);
    clip.resumeAt = 0;
    return seconds;
  } catch (error) {
    if (!t.controller.signal.aborted) clip.resumeAt = Math.max(clip.resumeAt, player.currentTime || 0);
    throw error;
  } finally {
    if (current === t) {
      player.hidden = true;
      t.nativePrompt = "";
    }
  }
}

async function playQueue(t) {
  if (current !== t || t.playing || t.mediaFailed || !enabledAudio || !t.clips[t.cursor]?.ready) return;
  t.playing = true;
  controls();
  try {
    while (current === t && !t.mediaFailed && t.clips[t.cursor]?.ready) {
      const clip = t.clips[t.cursor];
      const seconds = await playClip(t, clip);
      if (current !== t) return;
      markHeard(t, clip, seconds);
      prepareVideos(t);
      controls();
    }
  } catch (error) {
    if (current === t && !t.mediaFailed) {
      enabledAudio = false;
      t.captions.hide();
      t.nativePrompt = error.name === "NotAllowedError" ? "请点“播放回复”启用声音。" : "配音未能播放，点“播放回复”重试。";
    }
  } finally {
    t.playing = false;
    if (current === t) {
      if (!t.reading && (t.mediaFailed || t.cursor >= t.clips.length)) {
        showVideo(null);
        t.captions.finish();
      }
      controls();
    }
  }
}

function makeLiveVideo(t, event) {
  const source = {rawVideo:event.video_url, videoSrc:event.video_url, region:event.region};
  if (source.region && regionView) void regionView.prepare(source.region).catch(() => {});
  // Only the first group benefits from early startup. Later groups use the native decoder.
  if (event.index === 1 && event.progressive) {
    source.livePlayer = localLiveVideo(event.video_url, t.controller.signal);
    if (source.livePlayer) source.videoSrc = source.livePlayer.url;
  }
  return source;
}

function discardPreload(source) {
  source.livePlayer?.dispose();
  const node = source.node;
  if (node?.getAttribute("src") === source.videoSrc && !node.classList.contains("on-air")) {
    node.muted = true;
    node.pause();
    node.removeAttribute("src");
    node.load();
  }
}

function preloadVideo(t, event) {
  if (!event.video_url || !Number.isInteger(event.index) || event.index < 1 ||
      t.preloads.has(event.index) || t.clips.some(c => c.index === event.index)) return;
  const source = makeLiveVideo(t, event);
  t.preloads.set(event.index, source);
  // Hidden, muted decoder only. A normal audio event grants permission to play.
  prepareVideos(t);
}

function enqueue(t, event) {
  const through = event.through ?? event.index ?? t.clips.length + 1;
  const clip = {index:event.index, region:event.region, url:event.audio_url, through, metadata:event.live ? metadataFor(t, event.index) : null, ready:false, videoSrc:"", blobUrl:"", videoError:"",
    duration:Number.isFinite(event.duration) ? event.duration : 0, resumeAt:0};
  const prepared = t.preloads.get(event.index);
  t.preloads.delete(event.index);
  if (prepared && prepared.rawVideo !== event.video_url) discardPreload(prepared);
  t.clips.push(clip);
  void (async () => {
    if (prepared && prepared.rawVideo === event.video_url) {
      Object.assign(clip, prepared);
      clip.region = event.region || prepared.region;
    } else if ((event.live || event.progressive) && event.video_url) {
      Object.assign(clip, makeLiveVideo(t, event));
    } else if (event.video_url) {
      try {
        const result = await fetch(event.video_url, {signal:t.controller.signal});
        if (!result.ok) throw new Error();
        const blob = await result.blob();
        if (current !== t) return;
        clip.blobUrl = URL.createObjectURL(blob);
        clip.videoSrc = clip.blobUrl;
      } catch {
        clip.videoError = "视频暂时无法读取，改用配音。";
      }
    } else {
      clip.videoError = "口型暂时无法生成，改用配音。";
    }
    if (current !== t) return;
    clip.ready = true;
    prepareVideos(t);
    controls();
    void playQueue(t);
  })();
}

async function sendMessage(message, source, draftId) {
  message = message.trim();
  if (!message) return;
  interruptCurrent();
  if (source === "text") enableAudio();
  notice = "";
  input.value = "";
  const id = crypto.randomUUID();
  performance.mark("zhou:submit", {detail:{turn_id:id, source}});
  const day = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Shanghai"}).format(new Date());
  const t = {id, controller:new AbortController(), sentences:[], clips:[], cursor:0, heard:0,
    playedMs:0, offsetMs:0, samplePosition:null, metadata:new Map(), preloads:new Map(), mediaFailed:false,
    reading:true, playing:false, started:false, row:addRow(id, message, "", day, source)};
  t.captions = new SpeechCaptions(bubble, bubbleText, text => {
    if (t.row.reply.textContent === text) return;
    const follow = atBottom();
    t.row.reply.textContent = text;
    if (follow) scrollEnd();
  });
  current = t;
  t.captions.thinking();
  annotate(t.row, "streaming");
  scrollEnd();
  controls();
  try {
    // Flush interrupts before the model reads the previous turn for its next reply.
    await Promise.all([...pendingProgress.values()].map(sync));
    if (current !== t) return;
    t.started = true;
    const response = await fetch("/api/chat-stream?with_audio=true&with_video=true", {
      method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({message, turn_id:id, source, draft_id:draftId, ...(regionView?.ready ? {roi_ready:true} : {})}), signal:t.controller.signal
    });
    let completed = false;
    for await (const event of readEvents(response)) {
      if (current !== t) return;
      if (event.type === "sentence") {
        t.sentences.push(event.text);
      } else if (event.type === "caption") {
        t.captions.receive(event);
      } else if (event.type === "video_preload") {
        preloadVideo(t, event);
      } else if (event.type === "audio") {
        enqueue(t, event);
      } else if (event.type === "audio_meta") {
        receiveMetadata(t, event);
      } else if (event.type === "error") {
        throw new Error(event.text || "回复中断");
      } else if (event.type === "done") {
        completed = true;
        break;
      }
    }
    if (!completed || t.clips.some(clip => clip.metadata && !clip.metadata.final)) {
      throw new Error("连接提前结束，回复未完成");
    }
    annotate(t.row, "completed");
  } catch (error) {
    if (current === t) {
      t.error = error.message;
      t.mediaFailed = t.clips.some(clip => clip.metadata && !clip.metadata.final);
      if (t.mediaFailed && !t.clips[t.cursor]?.metadata?.final) {
        t.samplePosition?.();
        t.controller.abort();
        stopMedia();
      }
      annotate(t.row, "failed");
    }
  } finally {
    t.reading = false;
    for (const source of t.preloads.values()) discardPreload(source);
    t.preloads.clear();
    closeMetadata(t);
    if (current === t) {
      if (!t.playing && (t.mediaFailed || t.cursor >= t.clips.length)) {
        showVideo(null);
        t.captions.finish();
      }
      controls();
    }
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  if (!recording) void sendMessage(input.value, "text");
});

speakButton.addEventListener("click", () => {
  const t = current;
  if (!t || t.playing || t.mediaFailed) return;
  if (t.cursor >= t.clips.length) {
    t.captions.reset();
    t.cursor = 0;
    t.offsetMs = 0;
    for (const clip of t.clips) {
      if (clip.livePlayer) {
        clip.livePlayer.dispose();
        clip.livePlayer = null;
        clip.videoSrc = clip.rawVideo;
      }
    }
  }
  t.nativePrompt = "";
  enableAudio();
  void playQueue(t);
});

function cancelMic() {
  const active = recording;
  if (!active) return;
  recording = null;
  active.input.cancel();
  input.value = active.draft;
  notice = "";
  controls();
}

mic.addEventListener("click", () => {
  if (recording) {
    if (recording.phase === "listening") void recording.input.finish();
    else cancelMic();
    return;
  }
  interruptCurrent();
  enableAudio();
  notice = "";
  const active = {phase:"starting", draft:input.value};
  recording = active;
  active.input = new VoiceInput({
    onState(state) {
      if (recording !== active) return;
      active.phase = state;
      controls();
    },
    onPartial(text) {
      if (recording === active && text) input.value = text;
    },
    onResult(text, draftId) {
      if (recording !== active) return;
      recording = null;
      if (text) void sendMessage(text, "voice", draftId);
      else { input.value = active.draft; notice = "没有识别到讲话，可以再点麦克风或直接打字。"; controls(); }
    },
    onError(message) {
      if (recording !== active) return;
      recording = null;
      notice = message || "无法使用麦克风，请重试或直接打字。";
      controls();
    }
  });
  controls();
  void active.input.start();
});

window.addEventListener("pagehide", event => {
  if (!event.persisted) historyChannel?.close();
  cancelMic();
  interruptCurrent({unloading:true});
  regionView?.close();
  for (const {id, heard, playedMs, interrupted} of pendingProgress.values()) {
    const body = new Blob([JSON.stringify({heard, played_ms:playedMs, interrupted})], {type:"application/json"});
    navigator.sendBeacon("/api/turns/" + id + "/progress", body);
  }
});
controls();
