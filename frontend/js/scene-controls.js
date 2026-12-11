import { closeMemory, backInMemory } from "/memory-controls.js";

const scene = document.querySelector("#scene");
const phone = document.querySelector("#secret-phone");
const toggle = document.querySelector("#secret-toggle");
const closePhone = document.querySelector("#phone-close");
const input = document.querySelector("#message");
const send = document.querySelector("#send");
const form = document.querySelector("#chat-form");
const history = document.querySelector("#history");
const full = document.querySelector("#fullscreen");
const notice = document.querySelector("#view-notice");

function fitKeyboard() {
  const visible = window.visualViewport;
  if (!visible || phone.hidden) return;
  const gap = Math.max(0, scene.clientHeight - visible.height - visible.offsetTop);
  scene.style.setProperty("--visible-height", visible.height + "px");
  scene.style.setProperty("--keyboard-gap", gap + "px");
}

function setPhone(open) {
  phone.hidden = !open;
  scene.classList.toggle("phone-open", open);
  toggle.setAttribute("aria-expanded", String(open));
  if (open) {
    fitKeyboard();
    history.scrollTop = history.scrollHeight;
    (input.readOnly ? closePhone : input).focus({preventScroll:true});
  } else {
    closeMemory(false);
    scene.style.removeProperty("--visible-height");
    scene.style.removeProperty("--keyboard-gap");
    toggle.focus({preventScroll:true});
  }
}

toggle.addEventListener("click", () => setPhone(phone.hidden));
closePhone.addEventListener("click", () => setPhone(false));
window.visualViewport?.addEventListener("resize", fitKeyboard);
window.visualViewport?.addEventListener("scroll", fitKeyboard);
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !event.isComposing && !phone.hidden) {
    event.preventDefault();
    if (!backInMemory()) setPhone(false);
  }
});

// Some IMEs dispatch the confirming Enter just after compositionend.
let committedAt = -Infinity;
input.addEventListener("compositionend", () => { committedAt = performance.now(); });
input.addEventListener("keydown", event => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing ||
      event.keyCode === 229 || performance.now() - committedAt < 50) return;
  event.preventDefault();
  if (!send.disabled && input.value.trim()) form.requestSubmit(send);
});
form.addEventListener("submit", () => {
  if (!send.disabled && input.value.trim()) setPhone(false);
}, {capture:true});

function fullElement() {
  return document.fullscreenElement || document.webkitFullscreenElement;
}
function syncFullscreen() {
  const active = !!fullElement();
  const label = active ? "退出全屏" : "进入全屏";
  full.setAttribute("aria-pressed", String(active));
  full.setAttribute("aria-label", label);
  full.title = label;
}

const requestFull = scene.requestFullscreen || scene.webkitRequestFullscreen;
const exitFull = document.exitFullscreen || document.webkitExitFullscreen;
if (!requestFull || !exitFull) full.hidden = true;
let noticeTimer;
full.addEventListener("click", async () => {
  try {
    if (fullElement()) await exitFull.call(document);
    else await requestFull.call(scene);
    notice.hidden = true;
  } catch {
    notice.textContent = "请从浏览器菜单进入全屏。";
    notice.hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { notice.hidden = true; }, 5500);
  }
});
document.addEventListener("fullscreenchange", syncFullscreen);
document.addEventListener("webkitfullscreenchange", syncFullscreen);
syncFullscreen();
