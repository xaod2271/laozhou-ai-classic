const byId = id => document.getElementById(id);
const camera = byId("camera-toggle");
const card = byId("meeting-card");
const description = byId("meeting-status");
const nameForm = byId("visitor-form");
const visitor = byId("visitor-name");
const consent = byId("face-consent");
const skip = byId("skip-name");
const keep = byId("keep-turn");

let state = {phase:"locked", visit:null};
let callbacks, stream, capturing = false, generation = 0, sequence = Promise.resolve();
let completed = null, lastEvent = null, warning = "", warningUntil = 0;
let timer, expiry, lastFrame = 0;
const video = document.createElement("video");
video.muted = video.playsInline = true;
const canvas = document.createElement("canvas");

export const visitId = () => state.visit;
export const meetingPhase = () => state.phase;
export const isKnown = () => state.phase === "known" && capturing && !document.hidden;
export const maySpeak = () => !document.hidden && (state.phase === "guest" || isKnown() || state.phase === "ask_name");
export const mayReceiveEvent = () => !document.hidden && capturing && state.visit !== null;
export const askingName = () => state.phase === "ask_name";

export async function meetingRequest(path, method = "GET", value, options = {}) {
  const response = await fetch("/api/meeting/" + path, {
    method, cache:"no-store", credentials:"same-origin", redirect:"error",
    headers: value !== undefined ? {"Content-Type":"application/json"} : undefined,
    body: value !== undefined ? JSON.stringify(value) : undefined,
    signal: AbortSignal.timeout(6500), ...options
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "操作未完成，请重试。");
  return data;
}

function enqueue(job) {
  const task = sequence.then(job);
  sequence = task.catch(() => {});
  return task;
}

function paint() {
  const visibleName = state.name || "";
  const labels = {
    waiting:"请一人正对镜头。", none:"等待访客入镜。", multiple:"镜头中有多人，请一人正对镜头。",
    poor:"请面向镜头，将脸移到光线清晰处。", uncertain:"正在确认，请保持正面稍候。",
    ask_name:"第一次见面，可以说出或输入你的称呼。",
    consent:"请确认是否保存脸部信息。", enrolling:"请保持正脸，正在登记。",
    known:visibleName + " · 已识别", guest:capturing ? "临时聊天" : "人脸在本机识别。对话、语音和选中的记忆会发送至百炼，可能产生费用。", locked:capturing ? "正在打开摄像头…" : ""
  };
  description.textContent = warning || labels[state.phase] || "";
  card.hidden = !description.textContent;
  byId("restart-guest").hidden = capturing || state.visit !== null || !warning;
  camera.textContent = capturing ? "关闭见面识别" : "开启见面识别";
  camera.setAttribute("aria-pressed", String(capturing));
  nameForm.hidden = !askingName();
  skip.hidden = !askingName();
  consent.hidden = state.phase !== "consent";
  keep.hidden = !(isKnown() && completed && byId("memory-panel").hidden);
  byId("memory-toggle").hidden = !isKnown();
}

function forgetVisible() {
  completed = null;
  lastEvent = null;
  visitor.value = "";
  callbacks?.reset();
  window.dispatchEvent(new Event("zhou:visit-changed"));
}

function accept(next) {
  if (!Number.isSafeInteger(next?.visit) || typeof next?.phase !== "string") throw new Error("无法确认本次会面，请重新打开摄像头。");
  const boundary = next.visit !== state.visit || (state.phase === "known" && next.phase !== "known");
  if (boundary) forgetVisible();
  else if (next.phase !== "ask_name") visitor.value = "";
  state = next;
  if (boundary || performance.now() >= warningUntil) warning = "";
  paint();
  callbacks?.controls();
  if (next.event && next.event !== lastEvent && mayReceiveEvent()) {
    lastEvent = next.event;
    callbacks?.greet(next.event);
  }
}

function fail(error) {
  warning = error?.message || "会面中断，请重新开启。";
  warningUntil = performance.now() + 4500;
  paint();
}

function hideVisit() {
  state = {phase:"locked", visit:null};
  forgetVisible();
  paint();
  callbacks?.controls();
}

export async function mutateVisit(path, method, visit, payload, beforeApply) {
  const epoch = generation;
  return enqueue(async () => {
    if (visit == null || visit !== state.visit || epoch !== generation) throw new Error("当前访客已变化。");
    const next = await meetingRequest(path, method, payload);
    if (visit !== state.visit || epoch !== generation) return false;
    beforeApply?.();
    accept(next);
    return true;
  });
}

function change(path, payload) {
  return mutateVisit(path, "POST", state.visit, {visit:state.visit,...payload});
}

export async function submitName(text) {
  if (!askingName()) return;
  const name = text.trim().replace(/^(?:我叫|我名叫|叫我|我的名字是)\s*/, "").replace(/[。！!，,]+$/, "").trim();
  if (!name || [...name].length > 32) return fail(new Error("请只填写想让老周使用的称呼，最多 32 字。"));
  return change("name", {name}).catch(fail);
}

export function setCompletedTurn(id) {
  completed = isKnown() ? id : null;
  paint();
}
export function refreshMeetingControls() { paint(); }

function releaseCamera() {
  clearTimeout(timer);
  clearTimeout(expiry);
  stream?.getTracks().forEach(track => track.stop());
  stream = null;
  video.pause();
  video.srcObject = null;
  canvas.width = canvas.height = 0;
}

async function stopCamera(reason = "") {
  const oldVisit = state.visit;
  const epoch = ++generation;
  capturing = false;
  releaseCamera();
  hideVisit();
  warning = reason;
  paint();
  await enqueue(async () => {
    if (epoch !== generation) return;
    if (oldVisit == null) {
      // A cancelled permission dialog has no new server identity. Require a user action to reconnect.
      camera.disabled = false;
      return;
    }
    const next = await meetingRequest("stop?visit=" + oldVisit, "POST");
    if (epoch !== generation) return;
    accept(next);
    warning = reason;
    paint();
    camera.disabled = false;
  }).catch(error => { if (epoch === generation) fail(new Error([reason, error.message].filter(Boolean).join(" "))); });
}

function stopWithError(error) {
  const reason = error.name === "NotAllowedError" ? "摄像头未获授权。请在浏览器和设备的摄像头设置里允许访问，再重新开启。" :
    error.name === "NotFoundError" ? "找不到可用的摄像头。" : error.message || "摄像头无法使用。";
  void stopCamera(reason);
}

async function snapshot(epoch) {
  if (epoch !== generation || !capturing || document.hidden) return;
  try {
    if (!video.videoWidth || !video.videoHeight) throw new Error("摄像头没有返回画面，请重新开启。");
    const sampledVisit = state.visit;
    const captureToken = state.phase === "enrolling" ? state.capture_token : null;
    const ratio = Math.min(1, 640 / video.videoWidth);
    canvas.width = Math.round(video.videoWidth * ratio);
    canvas.height = Math.max(1, Math.round(video.videoHeight * ratio));
    canvas.getContext("2d", {alpha:false}).drawImage(video, 0, 0, canvas.width, canvas.height);
    const jpeg = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", .88));
    canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
    if (!jpeg) throw new Error("读取摄像头画面失败。");
    await enqueue(async () => {
      if (epoch !== generation || !capturing || document.hidden) return;
      if (sampledVisit !== state.visit || (state.capture_token || null) !== (captureToken || null)) return;
      const query = new URLSearchParams({visit:sampledVisit});
      if (captureToken) query.set("capture_token", captureToken);
      const next = await meetingRequest("frame?" + query, "POST", undefined, {
        headers:{"Content-Type":"image/jpeg"}, body:jpeg, signal:AbortSignal.timeout(4500)
      });
      if (epoch !== generation || !capturing || document.hidden) return;
      lastFrame = performance.now();
      clearTimeout(expiry);
      accept(next);
      window.dispatchEvent(new Event("zhou:fresh-frame"));
      // Immediately mask personal output if the next scan stalls.
      if (next.phase === "known") expiry = setTimeout(() => {
        if (epoch === generation && performance.now() - lastFrame >= 2000) void stopCamera("画面确认超时，请重新开启见面识别。");
      }, 2200);
    });
    if (epoch === generation && capturing) timer = setTimeout(() => void snapshot(epoch), 300);
  } catch (error) { if (epoch === generation) stopWithError(error); }
}

function beginCamera() {
  callbacks?.prime();
  warning = "";
  if (!navigator.mediaDevices?.getUserMedia) return fail(new Error("请从本机 localhost 或 HTTPS 页面打开，以启用摄像头。"));
  const guest = state.visit;
  const epoch = ++generation;
  capturing = true;
  hideVisit();
  state = {phase:"waiting", visit:guest};
  (async () => {
    // The click is the only path that requests device access.
    const acquired = await navigator.mediaDevices.getUserMedia({audio:false, video:{
      facingMode:{ideal:"user"}, width:{ideal:640}, height:{ideal:480}
    }});
    if (epoch !== generation || document.hidden) { acquired.getTracks().forEach(track => track.stop()); return; }
    stream = acquired;
    const track = stream.getVideoTracks()[0];
    track.addEventListener("ended", () => { if (capturing && generation === epoch) void stopCamera("摄像头已断开。"); }, {once:true});
    track.addEventListener("mute", () => { if (capturing && generation === epoch) void stopCamera("摄像头暂停，请重新开启。"); }, {once:true});
    video.srcObject = stream;
    await video.play();
    if (generation !== epoch) return;
    if (guest == null) {
      const next = await enqueue(() => meetingRequest("start", "POST"));
      if (generation !== epoch) return;
      state = {phase:"waiting", visit:next.visit};
    } else state = {phase:"waiting", visit:guest};
    paint();
    await snapshot(epoch);
  })().catch(error => { if (epoch === generation) stopWithError(error); });
}

export function initMeeting(handlers) {
  callbacks = handlers;
  const startSession = () => {
    const epoch = generation;
    camera.disabled = true;
    enqueue(() => meetingRequest("start", "POST")).then(next => {
      if (epoch === generation) accept(next);
    }).catch(fail).finally(() => { camera.disabled = false; callbacks?.controls(); });
  };
  byId("restart-guest").addEventListener("click", startSession);
  camera.addEventListener("click", () => capturing ? void stopCamera() : beginCamera());
  nameForm.addEventListener("submit", event => { event.preventDefault(); void submitName(visitor.value); });
  byId("allow-face").addEventListener("click", () => { void change("consent", {agree:true}).catch(fail); });
  byId("decline-face").addEventListener("click", () => { void change("consent", {agree:false}).catch(fail); });
  skip.addEventListener("click", () => { void change("consent", {agree:false}).catch(fail); });
  keep.addEventListener("click", async () => {
    if (!completed || !isKnown() || keep.disabled) return;
    const turn = completed, visit = state.visit;
    keep.disabled = true;
    try {
      await meetingRequest("remember", "POST", {visit,turn_id:turn});
      if (visit === state.visit && isKnown()) {
        if (completed === turn) setCompletedTurn(null);
        warning = "这轮对话已记住。"; warningUntil = performance.now() + 2500; paint();
      }
    } catch (error) { if (visit === state.visit) fail(error); }
    finally { keep.disabled = false; }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (capturing) void stopCamera();
      else { forgetVisible(); callbacks?.controls(); }
    } else callbacks?.controls();
  });
  window.addEventListener("pagehide", () => {
    const visit = state.visit;
    ++generation; capturing = false;
    releaseCamera(); hideVisit();
    if (visit != null) navigator.sendBeacon("/api/meeting/stop?visit=" + visit);
  });
  window.addEventListener("zhou:session-expired", () => {
    // A restarted local service has forgotten the prior visit. Begin as a fresh guest.
    ++generation;
    capturing = false;
    releaseCamera();
    hideVisit();
    startSession();
  });
  window.addEventListener("pageshow", event => { if (event.persisted) startSession(); });
  startSession();
  paint();
}

export function finishRemoval() {
  capturing = false;
  ++generation;
  releaseCamera();
  hideVisit();
}
