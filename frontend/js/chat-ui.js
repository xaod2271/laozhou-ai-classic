import { initMeeting, visitId, meetingPhase, maySpeak, mayReceiveEvent, askingName, submitName, setCompletedTurn } from "/meeting.js";
import { SpeechCaptions } from "/captions.js";
import { localLiveVideo } from "/local-mse.js";
import { DevicePcm } from "/device-pcm.js";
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


const idle = document.querySelector("#idle");
const videoLayers = [...document.querySelectorAll("#avatar .speech")];
const composite = document.querySelector("#speech-composite");
let regionView, device = null, mouth, outputContext, audioElementNode, elementAnalyser;
let handsFree = false, ambientInput = null, echoTailUntil = 0;
const handsButton = document.querySelector("#hands-free");
const voiceConsent = document.querySelector("#voice-consent");
const scene = document.querySelector("#scene");
const kiosk = new URLSearchParams(location.search).get("device") === "1";
const deviceMetrics = [];
const savedSwitches = {mic:document.querySelector("#boot-voice"),camera:document.querySelector("#boot-camera")};
const bootPending = {mic:false,camera:false};
let resumeMicVisit = null, bootScheduled = false;
const preferenceKey = name => "zhou-device:auto-"+name;

function loadDevicePreferences() {
  document.querySelector("#device-settings").hidden = false;
  for (const [name, box] of Object.entries(savedSwitches)) {
    try { box.checked = localStorage.getItem(preferenceKey(name)) === "1"; }
    catch { box.checked = false; }
    bootPending[name] = box.checked;
    box.addEventListener("change", () => {
      const note = document.querySelector("#preference-notice");
      try {
        if (box.checked) localStorage.setItem(preferenceKey(name), "1");
        else localStorage.removeItem(preferenceKey(name));
        note.textContent = box.checked ? "已保存，下次启动生效。" : "已关闭。";
      } catch { box.checked=false; note.textContent = "本机无法保存启动偏好。"; }
      bootPending[name] = false;
      if (box.checked) return;
      if (name === "mic") { stopHandsFree(); controls(); }
      else if (document.querySelector("#camera-toggle").getAttribute("aria-pressed") === "true") document.querySelector("#camera-toggle").click();
    });
  }
}

function checkBootPreferences() {
  if (bootScheduled || !(bootPending.mic || bootPending.camera)) return;
  bootScheduled = true;
  queueMicrotask(() => {
    bootScheduled = false;
    if (!device || document.hidden || visitId() === null) return;
    const camera = document.querySelector("#camera-toggle");
    if (bootPending.camera) {
      if (camera.disabled) return;
      bootPending.camera = false;
      if (camera.getAttribute("aria-pressed") !== "true") { camera.click(); return; }
    }
    if (bootPending.mic && navigator.onLine && maySpeak()) {
      bootPending.mic = false;
      startHandsFree();
    }
  });
}

fetch("/api/device/status", {cache:"no-store", signal:AbortSignal.timeout(3500)})
  .then(response => response.ok ? response.json() : null).catch(() => null)
  .then(async config => {
    if (config?.device || (!config && kiosk)) {
      device = config || {device:true, renderer:"audio"};
      scene.dataset.device = "true";
      Object.defineProperty(window, "zhouDeviceMetrics", {get:() => deviceMetrics.map(item => ({...item}))});
      handsButton.hidden = false;
      loadDevicePreferences();
      controls();
      if (device.renderer === "audio") {
        const mod = await import("/device-mouth.js");
        mouth = await mod.attachDeviceMouth(idle);
        return;
      }
    }
    const {createRegionView} = await import("/roi-view.js");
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
  if (device?.renderer === "audio" && window.AudioContext) {
    try {
      outputContext ||= new AudioContext();
      if (outputContext.state !== "running") void outputContext.resume().catch(() => {});
    } catch { /* Native WAV remains available. */ }
  }
  void idle.play().catch(() => {});
  if (mediaPrimed || !silentSource) return;
  mediaPrimed = true;
  // Prime the same media elements that will play the server's answer after this gesture.
  const nodes = device?.renderer === "audio" ? [player] : [...videoLayers, player];
  for (const node of nodes) {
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

function markTurn(t, name) {
  const mark = "zhou:" + name;
  if (performance.getEntriesByName(mark).length >= 64) performance.clearMarks(mark);
  performance.mark(mark, {detail:{turn_id:t.id}});
  if (device) t.timings[name] ??= performance.now();
}

function finishDeviceMetrics(t, outcome) {
  if (!device || t.measured || !t.started) return;
  t.measured = true;
  const stamp = t.timings;
  const delta = (end, start) => Number.isFinite(end) && Number.isFinite(start) ? Math.round(end-start) : null;
  const quality = idle.getVideoPlaybackQuality?.();
  const record = {outcome, source:t.source,
    voice_end_to_submit_ms:delta(t.submitted, t.voiceEndAt),
    request_to_headers_ms:delta(stamp["reply-headers"],t.submitted),
    request_to_first_text_ms:delta(stamp["first-text"],t.submitted),
    request_to_first_pcm_ms:delta(stamp["first-pcm"],t.submitted),
    request_to_playback_ms:delta(stamp["first-audio"],t.submitted),
    voice_end_to_playback_ms:delta(stamp["first-audio"],t.voiceEndAt),
    pcm_underruns:t.clips.reduce((n,clip)=>n+(clip.pcm?.underruns || 0),0),
    pcm_gap_ms:Math.round(1000*t.clips.reduce((n,clip)=>n+(clip.pcm?.gapSeconds || 0),0)),
    idle_total_frames:quality && t.initialQuality ? quality.totalVideoFrames-t.initialQuality.totalVideoFrames : null,
    idle_dropped_frames:quality && t.initialQuality ? quality.droppedVideoFrames-t.initialQuality.droppedVideoFrames : null};
  deviceMetrics.push(record);
  if (deviceMetrics.length > 24) deviceMetrics.shift();
  console.info("[zhou-device]", JSON.stringify(record));
}

function controls() {
  const t = current;
  if ((handsFree || !voiceConsent.hidden) && !maySpeak()) stopHandsFree();
  const recordingState = recording?.phase;
  const nowSpeaking = !!t?.playing || !!(t?.reading && t?.soundStarted);
  if (device) {
    checkBootPreferences();
    handsButton.disabled = !handsFree && resumeMicVisit === null && (!maySpeak() || !navigator.onLine);
    handsButton.setAttribute("aria-pressed", String(handsFree));
    handsButton.textContent = handsFree ? "关闭连续收音" : resumeMicVisit !== null ? "取消联网后恢复收音" : "开启连续对话";
    scene.dataset.state = document.hidden ? "resting" : !navigator.onLine ? "offline" : !maySpeak() ? "waiting" :
      recordingState === "transcribing" ? "recognizing" : recording ? "listening" :
      nowSpeaking ? (t.isGreeting ? "greeting" : "speaking") : t?.reading ? "thinking" :
      meetingPhase() === "ask_name" ? "visitor" : handsFree ? "listening" : "idle";
  }
  const hasClip = !!t?.clips.length;
  mic.setAttribute("aria-pressed", String(!!recording));
  mic.textContent = recordingState === "starting" ? "取消录音" :
    recordingState === "listening" ? "说完了" : recordingState === "transcribing" ? "取消识别" :
    (t && (t.reading || t.playing || t.heard < t.sentences.length) ? "点麦克风插话" : "麦克风");
  mic.disabled = !maySpeak();
  input.readOnly = !!recording || !maySpeak();
  send.disabled = !!recording || !maySpeak();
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
  if (device && !navigator.onLine) message = "网络已断开，恢复后可继续对话。";
  else if (!message && handsFree) message = nowSpeaking ? "老周在说话，可以开口插话。" : "连续收音中，可以直接讲话。";
  if (status.textContent !== message) status.textContent = message;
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

function clearVisit() {
  stopHandsFree();
  cancelMic();
  interruptCurrent({deleted:true});
  for (const item of pendingProgress.values()) item.controller?.abort();
  pendingProgress.clear();
  rows.clear();
  history.replaceChildren();
  input.value = notice = "";
  controls();
}

async function* readEvents(response, idleMs) {
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const error = new Error(typeof data.detail === "string" ? data.detail : "请求失败（HTTP " + response.status + "）");
    error.staleVisit = (response.status === 409 && /访客已变化|会面已变化/.test(error.message)) ||
      (response.status === 403 && error.message === "请重新开启本机会面");
    throw error;
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let rest = "";
  try {
    while (true) {
      let stalled;
      let result;
      try {
        if (idleMs) {
          const timeout = new Promise((_, reject) => {
            stalled = setTimeout(() => reject(new Error("回复连接长时间无数据，请再说一次。")), idleMs);
          });
          result = await Promise.race([reader.read(), timeout]);
        } else result = await reader.read();
      } finally { clearTimeout(stalled); }
      const {value = "", done} = result;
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
    item = {id: t.id, visit:t.visit, heard: 0, playedMs: 0, interrupted: false, sending: null};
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
        const response = await fetch("/api/meeting/turns/" + item.id + "/progress", {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({visit:item.visit, heard, played_ms:playedMs, interrupted}), signal:item.controller.signal
        });
        const expiredSession = response.status === 403 &&
          (await response.json().catch(() => ({}))).detail === "请重新开启本机会面";
        if (expiredSession || response.status === 409 || response.status === 404) {
          // Deleted/expired turns can no longer accept progress. Do not block future turns on them.
          pendingProgress.delete(item.id);
          return;
        }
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

function releasePcmBus(t) {
  if (!t.pcmBus) return;
  mouth?.stop();
  t.pcmBus.disconnect();
  t.pcmBus = null;
}

function interruptCurrent({unloading = false, deleted = false} = {}) {
  const t = current;
  if (!t) return;
  t.samplePosition?.();
  if (t.playing) echoTailUntil = performance.now() + 320;
  finishDeviceMetrics(t, t.error ? "failed" : t.reading || t.playing ? "interrupted" : "completed");
  current = null; // Invalidate late chunks and interrupted speak() completions synchronously.
  t.captions.close();
  closeMetadata(t);
  t.controller.abort();
  releasePcmBus(t);
  stopMedia();
  mouth?.stop();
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
            // Hold the last good composite while prefetch catches up. Keep the audio clock running.
            frameCallback = node.requestVideoFrameCallback(present);
            return;
          }
        }
        reveal();
        if (region) frameCallback = node.requestVideoFrameCallback(present);
      } catch (error) {
        if (!stopped) { node.pause(); fail(error); }
      }
    };
    const started = () => {
      if (current !== t) return;
      if (!t.soundStarted) { t.soundStarted = true; markTurn(t, "first-audio"); }
      if (!isVideo) return;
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
  if (clip.pcm) {
    const pcm = clip.pcm;
    const position = seconds => {
      if (current !== t || !seconds) return;
      if (!t.soundStarted) {
        t.soundStarted = true;
        markTurn(t, "first-audio");
      }
      t.captions.advance(clip.index, seconds);
      t.playedMs = Math.max(t.playedMs, t.offsetMs + Math.round(seconds * 1000));
    };
    t.samplePosition = () => position(pcm.position());
    try {
      const seconds = await pcm.play(position, analyser => mouth?.bind(analyser));
      checkPlaybackEnd(clip, seconds, 0.025);
      return seconds;
    } finally {
      t.samplePosition = null;
    }
  }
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
    if (device?.renderer === "audio" && outputContext?.state === "running") {
      try {
        if (!audioElementNode) {
          audioElementNode = outputContext.createMediaElementSource(player);
          elementAnalyser = outputContext.createAnalyser();
          audioElementNode.connect(elementAnalyser).connect(outputContext.destination);
        }
        mouth?.bind(elementAnalyser);
      } catch { /* The native audio output can still play. */ }
    }
    player.hidden = !!device;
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
      mouth?.stop();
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
      const clip = t.clips[t.cursor];
      if (clip?.pcm) {
        clip.resumeAt = clip.pcm.position();
        clip.pcm.dispose();
        if (clip.url) clip.pcm = null;
        else clip.pcmFallback = true;
      }
      enabledAudio = false;
      t.captions.hide();
      t.nativePrompt = error.name === "NotAllowedError" ? "请点“播放回复”启用声音。" : "配音未能播放，点“播放回复”重试。";
    }
  } finally {
    t.playing = false;
    echoTailUntil = performance.now() + 320;
    if (current === t) {
      if (!t.reading && (t.mediaFailed || t.cursor >= t.clips.length)) {
        finishDeviceMetrics(t, t.error ? "failed" : "completed");
        releasePcmBus(t);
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

function receivePcm(t, event) {
  if (device?.renderer !== "audio" || !Number.isInteger(event.index) || event.index < 1) return;
  if (!t.firstPcm) { t.firstPcm = true; markTurn(t, "first-pcm"); }
  let clip = t.clips.find(item => item.index === event.index);
  if (!clip) {
    // If the first bytes could not be scheduled, wait for the full local WAV for this whole group.
    if (!enabledAudio || outputContext?.state !== "running") {
      t.wavOnly.add(event.index);
      return;
    }
    if (t.wavOnly.has(event.index)) return;
    clip = {index:event.index, through:event.index, duration:0, resumeAt:0, ready:true,
      pcm:new DevicePcm(outputContext, event.rate, t.controller.signal)};
    const previous = t.clips.at(-1);
    t.clips.push(clip);
    if (!t.pcmBus) {
      t.pcmBus = outputContext.createAnalyser();
      t.pcmBus.connect(outputContext.destination);
    }
    // A blocked WAV fallback must finish in the ordinary queue before the next group starts.
    if (!previous || (previous.pcm?.final && previous.pcm.analyser && !previous.pcmFallback)) {
      clip.pcm.prepare(t.pcmBus, previous?.pcm.endTime || 0);
    }
  }
  if (clip.pcmFallback) return;
  clip.pcm.append(event.data);
  void playQueue(t);
}

function finishDeviceAudio(t, event) {
  const clip = t.clips.find(item => item.index === event.index && item.pcm);
  if (!clip) { enqueue(t, event); return; }
  if (!event.pcm_complete || !event.audio_url || !Number.isInteger(event.through) ||
      event.through < event.index || !(event.duration > 0)) throw Error("设备配音完成信息无效");
  Object.assign(clip, {through:event.through, duration:event.duration, url:event.audio_url});
  clip.pcm.finish();
  if (clip.pcmFallback) clip.pcm = null;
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
      clip.videoError = device?.renderer === "audio" ? "" : "口型暂时无法生成，改用配音。";
    }
    if (current !== t) return;
    clip.ready = true;
    prepareVideos(t);
    controls();
    void playQueue(t);
  })();
}

async function sendMessage(message, source, encounterEvent = null, voiceEndAt = null) {
  message = message.trim();
  if (!message || (encounterEvent ? !mayReceiveEvent() : !maySpeak())) return;
  if (!encounterEvent && askingName()) {
    enableAudio();
    input.value = "";
    await submitName(message);
    controls();
    return;
  }
  setCompletedTurn(null);
  interruptCurrent();
  if (source === "text") enableAudio();
  notice = "";
  input.value = "";
  const id = crypto.randomUUID();
  performance.mark("zhou:submit", {detail:{turn_id:id, source}});
  const day = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Shanghai"}).format(new Date());
  const t = {id, source, submitted:performance.now(), voiceEndAt, timings:{}, initialQuality:device && idle.getVideoPlaybackQuality?.(),
    visit:visitId(), isGreeting:!!encounterEvent, controller:new AbortController(), sentences:[], clips:[], cursor:0, heard:0,
    playedMs:0, offsetMs:0, samplePosition:null, wavOnly:new Set(), metadata:new Map(), preloads:new Map(), mediaFailed:false,
    reading:true, playing:false, started:false, row:addRow(id, encounterEvent ? "" : message, "", day, source)};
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
    const video = device?.renderer === "audio" ? "false" : "true";
    const opening = new AbortController();
    const headerTimer = device && setTimeout(() => opening.abort(), 25000);
    let response;
    try {
      response = await fetch("/api/meeting/chat-stream?with_audio=true&with_video=" + video, {
      method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({message, turn_id:id, source, visit:t.visit, event:encounterEvent, ...(regionView?.ready ? {roi_ready:true} : {})}),
        signal:device ? AbortSignal.any([t.controller.signal, opening.signal]) : t.controller.signal
      });
    } catch (error) {
      if (opening.signal.aborted) throw Error("服务连接超时，请再说一次。");
      throw error;
    } finally { clearTimeout(headerTimer); }
    let completed = false;
    markTurn(t, "reply-headers");
    for await (const event of readEvents(response, device ? 30000 : 0)) {
      if (current !== t) return;
      if (event.type === "sentence") {
        if (!t.sentences.length) markTurn(t, "first-text");
        t.sentences.push(event.text);
      } else if (event.type === "caption") {
        t.captions.receive(event);
      } else if (event.type === "video_preload") {
        preloadVideo(t, event);
      } else if (event.type === "pcm") {
        receivePcm(t, event);
      } else if (event.type === "audio") {
        finishDeviceAudio(t, event);
      } else if (event.type === "silent") {
        t.silent = true;
      } else if (event.type === "audio_meta") {
        receiveMetadata(t, event);
      } else if (event.type === "error") {
        throw new Error(event.text || "回复中断");
      } else if (event.type === "done") {
        completed = true;
        break;
      }
    }
    if (!completed || t.clips.some(clip => (clip.metadata && !clip.metadata.final) || (clip.pcm && !clip.pcm.final))) {
      throw new Error("连接提前结束，回复未完成");
    }
    if (t.silent && !t.sentences.length) {
      rows.delete(t.id);
      t.row.article.remove();
    } else if (!t.clips.length) {
      t.row.reply.textContent = t.sentences.join("");
      notice = "回复已显示在手机对话中。";
    }
    annotate(t.row, "completed");
    if (current === t && !encounterEvent) setCompletedTurn(t.id);
  } catch (error) {
    if (current === t) {
      if (device && error.staleVisit) {
        window.dispatchEvent(new Event("zhou:session-expired"));
        return;
      }
      t.error = error.message;
      t.mediaFailed = t.clips.some(clip => (clip.metadata && !clip.metadata.final) || (clip.pcm && !clip.pcm.final));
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
        finishDeviceMetrics(t, t.error ? "failed" : "completed");
        releasePcmBus(t);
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
      clip.pcm = null; // Explicit replay uses the finalized local WAV.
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

// Continuous listening is an explicit, visit-bound permission. A short local preroll
// is kept in VoiceInput; idle audio never leaves the device.
function showVoiceConsent(open) {
  voiceConsent.hidden = !open;
  handsButton.setAttribute("aria-expanded", String(open));
  if (open) document.querySelector("#allow-voice").focus({preventScroll:true});
}

function stopHandsFree() {
  handsFree = false;
  resumeMicVisit = null;
  showVoiceConsent(false);
  if (ambientInput) {
    ambientInput.input.cancel();
    if (recording === ambientInput) {
      recording = null;
      input.value = ambientInput.draft;
    }
    ambientInput = null;
  }
}

function listenAgain() {
  if (!handsFree || ambientInput || recording || !maySpeak() || !navigator.onLine) return;
  const active = {phase:"starting", draft:input.value};
  ambientInput = active;
  active.input = new VoiceInput({
    continuous:true,
    playbackActive:() => !!current?.playing || performance.now() < echoTailUntil,
    onSpeechStart() {
      if (ambientInput !== active || !handsFree || !maySpeak()) { stopHandsFree(); controls(); return; }
      if (current?.reading || current?.playing) interruptCurrent();
      active.draft = input.value;
      recording = active;
      active.phase = "listening";
      controls();
    },
    onState(phase) { active.phase = phase; if (recording === active) controls(); },
    onPartial(text) { if (recording === active && text) input.value = text; },
    onResult(text, _draft, voiceEndAt) {
      if (ambientInput !== active) return;
      recording = null;
      if (text && maySpeak()) void sendMessage(text, "voice", null, voiceEndAt);
      else { input.value = active.draft; controls(); }
    },
    onError(message) {
      if (ambientInput !== active) return;
      stopHandsFree();
      notice = message || "收音暂时中断，点“开启连续对话”重试。";
      controls();
    }
  });
  void active.input.start();
}

function startHandsFree() {
  if (handsFree || !maySpeak() || !navigator.onLine) return;
  cancelMic();
  enableAudio();
  handsFree = true;
  notice = "";
  listenAgain();
  controls();
}

handsButton.addEventListener("click", () => {
  bootPending.mic = false;
  if (handsFree || resumeMicVisit !== null) { stopHandsFree(); interruptCurrent(); notice = ""; }
  else if (maySpeak() && navigator.onLine) showVoiceConsent(voiceConsent.hidden);
  controls();
});
document.querySelector("#decline-voice").addEventListener("click", () => {
  showVoiceConsent(false);
  handsButton.focus({preventScroll:true});
});
document.querySelector("#allow-voice").addEventListener("click", () => {
  showVoiceConsent(false);
  startHandsFree();
  handsButton.focus({preventScroll:true});
});

window.addEventListener("offline", () => {
  if (!device) return;
  const resume = handsFree ? visitId() : null;
  stopHandsFree(); cancelMic(); interruptCurrent();
  resumeMicVisit = resume;
  controls();
});
function resumeSameVisit() {
  if (!navigator.onLine || resumeMicVisit === null) return;
  const previous = resumeMicVisit;
  resumeMicVisit = null;
  if (previous === visitId() && maySpeak()) startHandsFree();
}
window.addEventListener("zhou:fresh-frame", resumeSameVisit);
window.addEventListener("online", () => {
  if (!device) return;
  notice = "网络已恢复，可以继续聊天。";
  if (visitId() == null) document.querySelector("#restart-guest")?.click();
  else if (document.querySelector("#camera-toggle").getAttribute("aria-pressed") !== "true") resumeSameVisit();
  // With a camera, wait for a new server-confirmed frame before reviving a prior consent.
  controls();
});

mic.addEventListener("click", () => {
  if (handsFree && !recording) stopHandsFree();
  else if (handsFree && recording?.phase !== "listening") { stopHandsFree(); controls(); return; }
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
    onResult(text, _draft, voiceEndAt) {
      if (recording !== active) return;
      recording = null;
      if (text) void sendMessage(text, "voice", null, voiceEndAt);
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

window.addEventListener("pagehide", () => {
  stopHandsFree(); mouth?.stop(); regionView?.close();
});
initMeeting({
  controls,
  reset:clearVisit,
  prime:enableAudio,
  greet:event => { void sendMessage("见面", "text", event); }
});
controls();
