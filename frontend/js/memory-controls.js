import { visitId, isKnown, meetingRequest, refreshMeetingControls, mutateVisit, finishRemoval } from "/meeting.js";

const byId = id => document.getElementById(id);
const panel = byId("memory-panel");
const toggle = byId("memory-toggle");
const picker = byId("memory-day");
const list = byId("memory-turns");
const note = byId("memory-status");
const confirmBox = byId("memory-confirm");
const result = byId("memory-result");
let records = [], choice = null, version = 0, busy = false;
let selectedVisit = null, displayed = 0;

function current(v) { return !panel.hidden && isKnown() && selectedVisit === visitId() && v === version; }
function dayOf(row) { return row.created_at.slice(0, 10); }

function button(text, onclick) {
  const el = document.createElement("button");
  el.type = "button"; el.className = "memory-secondary"; el.textContent = text;
  el.addEventListener("click", onclick);
  return el;
}

function showList() {
  choice = null;
  confirmBox.hidden = true;
  byId("memory-browse").hidden = false;
  byId("memory-target").textContent = result.textContent = "";
}

function ask(title, detail, action) {
  if (!isKnown() || selectedVisit !== visitId() || busy) return;
  choice = action;
  byId("memory-confirm-title").textContent = title;
  byId("memory-target").textContent = detail;
  byId("memory-browse").hidden = true; confirmBox.hidden = false;
  result.textContent = "";
  byId("memory-cancel").focus();
}

function editRow(row, li) {
  if (!isKnown() || selectedVisit !== visitId()) return;
  const form = document.createElement("form");
  const question = document.createElement("textarea"), answer = document.createElement("textarea");
  question.value = row.question; answer.value = row.answer;
  question.setAttribute("aria-label", "更新保存的提问"); answer.setAttribute("aria-label", "更新保存的回复");
  question.required = true; question.maxLength = 4000; answer.maxLength = 12000;
  const save = button("保存修改", () => {}); save.type = "submit";
  const cancel = button("取消", draw);
  form.append(question, answer, save, cancel); li.replaceChildren(form);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy || !isKnown() || selectedVisit !== visitId()) return;
    const v = version;
    save.disabled = true;
    try {
      let keepOpen = false;
      const date = picker.value;
      const applied = await mutateVisit("memories/" + encodeURIComponent(row.memory_id), "PATCH", selectedVisit, {
        visit:selectedVisit, question:question.value.trim(), answer:answer.value.trim(), consent:true
      }, () => { keepOpen = current(v); });
      if (applied && keepOpen && isKnown()) open(date, "记忆已更新。");
    } catch (error) { if (current(v)) note.textContent = error.message; }
    finally { save.disabled = false; }
  });
  question.focus();
}

function draw(append = false) {
  if (append !== true) { list.replaceChildren(); displayed = 0; }
  const chunk = records.slice(displayed, displayed + 15);
  displayed += chunk.length;
  byId("memory-clear-day").disabled = !records.length;
  byId("memory-more").hidden = displayed >= records.length;
  for (const row of chunk) {
    const li = document.createElement("li"), details = document.createElement("details");
    const title = document.createElement("summary"), body = document.createElement("p");
    title.textContent = row.summary || row.question;
    body.textContent = (row.question || "") + (row.answer ? "\n老周　" + row.answer : "");
    body.className = "memory-answer";
    details.append(title, body);
    const actions = document.createElement("div");
    actions.append(button("编辑", () => editRow(row, li)), button("删除", () => ask(
      "删除这条记忆？", row.question, {path:"memories/" + encodeURIComponent(row.memory_id), rows:[row]}
    )));
    li.append(details, actions); list.append(li);
  }
}

async function loadDay(message = "") {
  if (!isKnown() || selectedVisit !== visitId()) return;
  const v = ++version, day = picker.value;
  records = []; draw();
  if (!day) return;
  note.textContent = "正在读取…";
  try {
    const data = await meetingRequest("profile?visit=" + selectedVisit + "&day=" + encodeURIComponent(day));
    if (!current(v)) return;
    records = data.memories; draw();
    note.textContent = message;
  } catch (error) {
    if (current(v)) { note.textContent = error.message; byId("memory-retry").hidden = false; }
  }
}

async function load(message = "", prevDay = picker.value) {
  if (!isKnown() || selectedVisit !== visitId()) return;
  const v = ++version;
  showList(); records = []; draw(); picker.replaceChildren(); picker.disabled = true;
  byId("memory-retry").hidden = true; note.textContent = message || "正在读取你的记忆…";
  try {
    const data = await meetingRequest("profile?visit=" + selectedVisit);
    if (!current(v)) return;
    byId("profile-name").value = data.name;
    for (const {day,count} of data.days) picker.add(new Option(day + " · " + count + " 条", day));
    if (data.days.some(item => item.day === prevDay)) picker.value = prevDay;
    picker.disabled = !data.days.length;
    if (picker.value) await loadDay(message);
    else note.textContent = message || "还没有授权保存的对话。";
  } catch (error) {
    if (current(v)) { note.textContent = error.message; byId("memory-retry").hidden = false; }
  }
}

function open(day = "", message = "") {
  if (!isKnown()) return;
  byId("history").hidden = byId("chat-form").hidden = true;
  selectedVisit = visitId(); panel.hidden = false;
  toggle.textContent = "返回聊天"; toggle.setAttribute("aria-expanded", "true");
  refreshMeetingControls(); void load(message, day);
}

export function closeMemory(focus = true) {
  ++version; selectedVisit = null; busy = false;
  records = []; choice = null; list.replaceChildren(); picker.replaceChildren(); showList();
  note.textContent = byId("profile-name").value = "";
  byId("history").hidden = byId("chat-form").hidden = false;
  panel.hidden = true; toggle.textContent = "我的记忆"; toggle.setAttribute("aria-expanded", "false");
  byId("memory-delete").disabled = false;
  refreshMeetingControls();
  if (focus && !toggle.hidden) toggle.focus();
}

export function backInMemory() {
  if (panel.hidden) return false;
  if (choice && !busy) showList(); else closeMemory();
  return true;
}

toggle.addEventListener("click", () => panel.hidden ? open() : closeMemory());
window.addEventListener("zhou:visit-changed", () => closeMemory(false));
picker.addEventListener("change", () => { void loadDay(); });
byId("memory-more").addEventListener("click", () => draw(true));
byId("memory-clear-day").addEventListener("click", () => ask(
  "清空这天的个人记忆？", picker.value,
  {path:"memories", day:picker.value, rows:records.filter(row => dayOf(row) === picker.value)}
));
byId("erase-profile").addEventListener("click", () => ask("删除你的身份？",
  "将永久删除你的姓名、登记照片、脸部特征和全部个人记忆。", {path:"profile"}));
byId("memory-retry").addEventListener("click", () => void load());
byId("memory-cancel").addEventListener("click", backInMemory);
byId("memory-delete").addEventListener("click", async () => {
  if (!choice || busy || !isKnown() || selectedVisit !== visitId()) return;
  const action = choice, v = version;
  const query = new URLSearchParams({visit:selectedVisit});
  if (action.day) query.set("day", action.day);
  busy = true; byId("memory-delete").disabled = true;
  try {
    let keepOpen = false;
    const prevDay = picker.value;
    const applied = await mutateVisit(action.path + "?" + query, "DELETE", selectedVisit, undefined, () => {
      keepOpen = current(v);
      if (action.path === "profile") finishRemoval();
    });
    if (applied && keepOpen && isKnown()) open(prevDay, "已删除。");
  } catch (error) { if (current(v)) result.textContent = error.message; }
  finally { busy = false; byId("memory-delete").disabled = false; }
});
byId("rename-profile").addEventListener("submit", async event => {
  event.preventDefault();
  if (!isKnown() || selectedVisit !== visitId() || busy) return;
  const name = byId("profile-name").value.trim(), v = version;
  if (!name) { note.textContent = "请输入称呼。"; return; }
  try {
    await mutateVisit("profile", "PATCH", selectedVisit, {visit:selectedVisit,name});
    if (current(v)) await load("称呼已更新。");
  } catch (error) { if (current(v)) note.textContent = error.message; }
});
