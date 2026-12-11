const byId = id => document.getElementById(id);
const toggle = byId("memory-toggle");
const panel = byId("memory-panel");
const browse = byId("memory-browse");
const date = byId("memory-day");
const clear = byId("memory-clear-day");
const list = byId("memory-turns");
const more = byId("memory-more");
const retry = byId("memory-retry");
const note = byId("memory-status");
const confirm = byId("memory-confirm");
const cancel = byId("memory-cancel");
const remove = byId("memory-delete");
const result = byId("memory-result");
const api = "/api/memory/days";

let reader;
let turns = [];
let displayed = 0;
let selection = null;
let deleting = false;

function preview(text, limit) {
  const chars = Array.from(text.trim());
  return chars.length > limit ? chars.slice(0, limit).join("") + "…" : text.trim();
}

function nextRead() {
  reader?.abort();
  reader = new AbortController();
  return reader.signal;
}

async function request(path, options) {
  const response = await fetch(path, {cache: "no-store", ...options});
  if (!response.ok) throw new Error("请求未完成");
  return response.json();
}

function resetList() {
  turns = [];
  displayed = 0;
  list.replaceChildren();
  clear.disabled = true;
  more.hidden = true;
  retry.hidden = true;
}

function showBrowse() {
  selection = null;
  confirm.hidden = true;
  browse.hidden = false;
  result.textContent = "";
}

function beginDelete(row, opener) {
  if (deleting || selection || !date.value || !turns.length) return;
  selection = { day: date.value, id: row?.id, opener };
  byId("memory-confirm-title").textContent = row ? "删除这条问答？" : "清空当天记录？";
  byId("memory-target").textContent = row
    ? date.value + " " + row.created_at.slice(11, 16) + "\n" + preview(row.question, 96)
    : date.value + " 的全部问答（当前 " + turns.length + " 条）";
  remove.textContent = row ? "确认删除" : "确认清空";
  result.textContent = "";
  cancel.disabled = remove.disabled = false;
  browse.hidden = true;
  confirm.hidden = false;
  panel.scrollTop = 0;
  cancel.focus({preventScroll:true});
}

function appendPage() {
  const chunk = document.createDocumentFragment();
  const end = Math.min(displayed + 15, turns.length);
  while (displayed < end) {
    const row = turns[displayed++];
    const li = document.createElement("li");
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    const time = document.createElement("time");
    time.dateTime = row.created_at;
    time.textContent = row.created_at.slice(11, 16);
    const question = document.createElement("span");
    const shortText = preview(row.question, 50);
    question.textContent = shortText;
    summary.append(time, question);
    const answer = document.createElement("p");
    answer.className = "memory-answer";
    details.append(summary, answer);
    details.addEventListener("toggle", () => {
      question.textContent = details.open ? row.question : shortText;
      if (!details.open) return;
      const visibleReply = byId("history").querySelector(`[data-turn-id="${CSS.escape(row.id)}"] p:last-of-type`);
      const savedReply = row.status === "completed" ? row.answer : row.heard_answer;
      const reply = visibleReply?.textContent ?? savedReply;
      answer.textContent = reply ? "老周　" + reply : "暂无已播放的回复";
    });

    const button = document.createElement("button");
    button.type = "button";
    button.className = "memory-remove";
    button.dataset.deleteTurn = row.id;
    button.textContent = "删除";
    button.setAttribute("aria-label", "删除问答：" + shortText);
    button.addEventListener("click", () => beginDelete(row, button));
    li.append(details, button);
    chunk.append(li);
  }
  list.append(chunk);
  more.hidden = displayed >= turns.length;
}

function listError(message) {
  note.textContent = message;
  retry.hidden = false;
}

async function loadTurns(day, message = "") {
  const signal = nextRead();
  resetList();
  note.textContent = message || "正在读取问答…";
  try {
    const data = await request(api + "/" + encodeURIComponent(day), {signal});
    if (signal.aborted) return;
    turns = data.turns.slice().reverse();
    appendPage();
    clear.disabled = !turns.length;
    note.textContent = message || (turns.length ? "" : "当天暂无聊天记录。");
  } catch {
    if (!signal.aborted) listError([message, "读取问答失败，请重试。"].filter(Boolean).join(" "));
  }
}

async function loadDays(preferred = "", message = "") {
  const signal = nextRead();
  showBrowse();
  resetList();
  date.replaceChildren();
  date.disabled = true;
  note.textContent = message || "正在读取日期…";
  try {
    const {days} = await request(api, {signal});
    if (signal.aborted) return;
    for (const {day, count} of days) date.add(new Option(day + " · " + count + " 条", day));
    if (!days.length) {
      note.textContent = [message, "暂无聊天记录。"].filter(Boolean).join(" ");
      return;
    }
    if (days.some(item => item.day === preferred)) date.value = preferred;
    date.disabled = false;
    await loadTurns(date.value, message);
  } catch {
    if (!signal.aborted) listError([message, "读取日期失败，请重试。"].filter(Boolean).join(" "));
  }
}

function openMemory() {
  byId("history").hidden = byId("chat-form").hidden = true;
  panel.hidden = false;
  toggle.textContent = "返回聊天";
  toggle.setAttribute("aria-expanded", "true");
  void loadDays();
}

export function closeMemory(focus = true) {
  if (panel.hidden) return;
  reader?.abort();
  showBrowse();
  resetList();
  date.replaceChildren();
  note.textContent = "";
  byId("memory-target").textContent = "";
  byId("history").hidden = byId("chat-form").hidden = false;
  panel.hidden = true;
  toggle.textContent = "清除聊天记录";
  toggle.setAttribute("aria-expanded", "false");
  if (focus) toggle.focus({preventScroll:true});
}

export function backInMemory() {
  if (panel.hidden) return false;
  if (selection && !deleting) {
    const opener = selection.opener;
    showBrowse();
    opener.focus();
  } else {
    closeMemory();
  }
  return true;
}

toggle.addEventListener("click", () => panel.hidden ? openMemory() : closeMemory());
date.addEventListener("change", () => { void loadTurns(date.value); });
clear.addEventListener("click", () => beginDelete(null, clear));
more.addEventListener("click", appendPage);
retry.addEventListener("click", () => { void loadDays(date.value); });
cancel.addEventListener("click", backInMemory);
remove.addEventListener("click", async () => {
  if (!selection || deleting) return;
  const action = selection;
  const path = api + "/" + encodeURIComponent(action.day)
    + (action.id ? "/turns/" + encodeURIComponent(action.id) : "");
  deleting = true;
  cancel.disabled = remove.disabled = true;
  result.textContent = "正在删除…";
  try {
    const {deleted_ids: ids} = await request(path, {method: "DELETE"});
    window.dispatchEvent(new CustomEvent("zhou:history-deleted", {detail:{ids, day:action.day}}));
    if (!panel.hidden) {
      const wasConfirming = selection === action;
      await loadDays(wasConfirming ? action.day : date.value,
        ids.length ? (action.id ? "已删除这条问答。" : "已清空 " + action.day + " 的问答。") : "这些记录已被删除。");
      if (wasConfirming && !panel.hidden && document.activeElement === document.body) {
        (date.disabled ? toggle : date).focus({preventScroll:true});
      }
    }
  } catch {
    if (selection === action) {
      result.textContent = "未能确认删除结果，请重试。";
      cancel.disabled = remove.disabled = false;
      cancel.focus();
    }
  } finally {
    deleting = false;
  }
});

window.addEventListener("zhou:history-deleted", e => {
  if (e.detail?.remote && !panel.hidden && !deleting) {
    const focusLost = !!selection;
    void loadDays(date.value, "记录已更新。");
    if (focusLost) toggle.focus({preventScroll:true});
  }
});
