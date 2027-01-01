// Control Hub page. Everything shown comes from /api/describe (the config) and /api/state
// (polled once a second). The page only ever sends ids back.
"use strict";

const $ = (id) => document.getElementById(id);
const LABEL = { off: "꺼짐", starting: "켜는 중", ready: "준비됨", stopping: "끄는 중", done: "끝남", failed: "오류" };
const ALIVE = ["starting", "ready", "stopping"];
const PAGES = ["run", "rec", "policy", "cam_align", "logs", "device", "tools", "profile", "all"];
const OLD_PAGES = { home: "run", scan: "device", "cam-align": "cam_align", align: "cam_align" };  // links from before the renewal
const FRAME_PAGES = ["rec", "policy"];
const WORK_PAGES = ["profile", "all"];  // pages with the process detail column
const LEVEL_LABEL = { ok: "정상", warn: "주의", bad: "문제", idle: "꺼짐" };
const DRY = "dry_run";     // the flag that keeps a process off the hardware: trial runs only
const OUTPUT_FLAGS = ["allow_hand", "allow_arm"];
const POLICY_PERMISSIONS = {
  mode_dry_run: [], mode_hand: ["allow_hand"], mode_arm: ["allow_arm"],
  mode_live: OUTPUT_FLAGS,
};
function policyPermissions(pid, flags) {
  if (pid !== "policy") return null;
  const mode = flags.find((id) => Object.hasOwn(POLICY_PERMISSIONS, id));
  return POLICY_PERMISSIONS[mode] ?? null;
}
const FINGERS = [["검지", 0], ["중지", 4], ["약지", 8], ["엄지", 12]];
const MOTOR_HOT_C = 60;  // shown as a warning; tune on the real hand
const INFO_LABEL = {
  path: "경로", by_id: "by-id", serial: "시리얼", usb_id: "USB id", product: "제품",
  speed_mbps: "USB 속도", latency_timer: "latency timer", rw: "읽기·쓰기", bus_path: "버스 위치", ms: "지연",
};
const ERROR_LINE = /\b(error|fatal|traceback|exception|failed|failure|no such file|not found|refused|denied|timed out|unreachable|cannot|abort(ed)?|segmentation fault|killed)\b/i;

let D = null;            // describe
let S = null;            // state
let page = "run";
let pageArg = null;      // device id on the device page, list id on the profile page
let openRow = null;      // main list row whose ⋯ is open
let selected = null;     // process id shown in the detail panel
const flagChoice = {};   // pid -> [flag ids] chosen on this page
const log = { pid: null, run: null, offset: 0, chosen: "", runsFor: null, busy: false };
const INCIDENT_FILLING_S = 40;
const ALERT_S = 60;      // an event stays on top this long unless it is resolved earlier
const logsView = { sid: null, dev: "", level: "problem", incident: null, file: null, detail: null, detailFor: null,
                   sessions: [], events: [], incidents: [], loadedAt: 0, busy: false };
const devEvents = { id: null, list: [], at: 0, busy: false };

// ---------- helpers ----------
function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function setHTML(el, html) {
  // Re-render only on change: replacing a button under the pointer would swallow the click.
  if (el._html !== html) { el.innerHTML = html; el._html = html; }
}
async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
  return data;
}
let toastTimer = null;
function toast(message, bad) {
  const el = $("toast");
  el.textContent = message;
  el.className = bad ? "toast bad" : "toast";
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 7000 : 2500);
}
function elapsed(since) {
  const s = Math.max(0, Math.round(S.time - since));
  if (s < 60) return `${s}초`;
  if (s < 3600) return `${Math.floor(s / 60)}분 ${s % 60}초`;
  return `${Math.floor(s / 3600)}시간 ${Math.floor((s % 3600) / 60)}분`;
}
function runLabel(run) {
  const m = /^(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)(\d\d)/.exec(run);
  return m ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}` : run;
}
const stateOf = (pid) => (S.processes[pid] || { state: "off", issues: [], blockers: [], dependents: [] });
const shortOf = (pid) => (D.processes[pid] ? D.processes[pid].short : pid);
const titleOf = (id) => (D.processes[id] || D.checks[id] || { title: id }).title;
function chosenFlags(pid) {
  const proc = D.processes[pid];
  if (!proc) return [];
  const chosen = flagChoice[pid] ?? proc.flags.filter((f) => f.default).map((f) => f.id);
  return chosen.filter((id) => id !== DRY);  // a normal start is always the real thing
}
function clock(t) {
  const d = new Date(t * 1000);
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
}
const devState = (id) => (S.devices && S.devices[id]) || { level: "idle", summary: "" };
function infoValue(key, value) {
  if (key === "rw") return value ? "가능" : "권한 없음";
  if (key === "speed_mbps") return `${value} Mbps`;
  if (key === "ms") return `${value} ms`;
  return Array.isArray(value) ? value.join(", ") : String(value);
}
// What a process runs with: the flags of the live run, otherwise what a start would use.
function activeFlags(pid) {
  const st = stateOf(pid);
  return ALIVE.includes(st.state) && st.flags ? st.flags : chosenFlags(pid);
}
function optionTags(pid) {
  const proc = D.processes[pid];
  if (!proc) return "";
  const on = proc.flags.filter((f) => activeFlags(pid).includes(f.id));
  return on.filter((f) => f.group || f.id === DRY).map((f) =>
    `<span class="tag ${f.group ? "" : "warn"}" title="${esc(f.group || f.label)}">${esc(f.group ? f.label : "dry-run")}</span>`).join("");
}
// Explanations stay folded; which ones a person opened is remembered, so the 1 s redraw keeps them.
const openKeys = (() => { try { return new Set(JSON.parse(localStorage.getItem("hub.open") || "[]")); } catch { return new Set(); } })();
const openAttr = (key) => (openKeys.has(key) ? "open" : "");
function more(key, summary, body, cls) {
  return `<details class="more ${cls || ""}" data-key="${esc(key)}" ${openAttr(key)}><summary>${esc(summary)}</summary>${body}</details>`;
}
// A small ⓘ beside a line; its text appears under the line only when opened.
function saveOpen() { try { localStorage.setItem("hub.open", JSON.stringify([...openKeys])); } catch { /* storage blocked */ } }
function infoButton(key) {
  const on = openKeys.has(key);
  return `<button type="button" class="info ${on ? "on" : ""}" data-action="info" data-id="${esc(key)}" aria-expanded="${on}" aria-label="설명" title="설명">i</button>`;
}
const infoBody = (key, text) => (openKeys.has(key) ? `<p class="help info-body">${esc(text)}</p>` : "");
function notesDone() {
  try { return JSON.parse(localStorage.getItem("hub.notes") || "{}"); } catch { return {}; }
}

// ---------- confirm dialog ----------
function confirmDialog(title, sub, items, okLabel, danger) {
  const dialog = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-sub").textContent = sub || "";
  $("confirm-items").innerHTML = items.map((text) =>
    `<label><input type="checkbox"><span>${esc(text)}</span></label>`).join("");
  const ok = $("confirm-ok");
  ok.textContent = okLabel;
  ok.className = danger ? "btn stop" : "btn primary";
  const boxes = [...dialog.querySelectorAll("input")];
  const sync = () => { ok.disabled = !boxes.every((b) => b.checked); };
  boxes.forEach((b) => b.addEventListener("change", sync));
  sync();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
    dialog.returnValue = "cancel";
    dialog.showModal();
  });
}

// ---------- actions ----------
async function act(fn) {
  try { await fn(); } catch (error) { toast(error.message, true); }
  tick();
}
async function startProcess(pid, trial) {  // false: the person said no
  if (pid === "arm_return_pose3") { await triggerReturnPose3(); return true; }
  const proc = D.processes[pid];
  const flags = trial ? [...chosenFlags(pid), DRY] : chosenFlags(pid);
  const missing = (policyPermissions(pid, flags) || []).filter((id) => !flags.includes(id));
  if (missing.length) {
    const labels = missing.map((id) => id === "allow_hand" ? "손 UDP 허용" : "팔 명령 허용");
    throw new Error(`모델 실행기 ⋯ 에서 ${labels.join(", ")} 항목을 체크하세요.`);
  }
  const items = proc.confirm_start
    .filter((c) => !c.unless_flag || !flags.includes(c.unless_flag)).map((c) => c.text);
  if (items.length) {
    const verb = proc.kind === "tool" ? "실행" : "켜기";
    if (!await confirmDialog(`${proc.title} ${verb}`, proc.where, items, verb)) return false;
  }
  if (WORK_PAGES.includes(page)) select(pid);
  await api(`/api/process/${pid}/start`, { flags, confirmed: items.length > 0 });
  return true;
}
// ---------- main list steps ----------
const mainProfile = (name) => D.profiles.find((p) => p.page === name) || (name === "run" ? D.profiles[0] : null);
// Up without us: the robot's own service (or a person) already runs it, so there is nothing to start.
function upOutside(pid) {
  const proc = D.processes[pid];
  return Boolean(proc && proc.ready_check && !needsStop(pid) && stateOf(pid).state !== "failed"
    && (S.checks[proc.ready_check] || {}).ok);
}
async function waitEnd(pid, seconds) {
  const until = Date.now() + seconds * 1000;
  while (Date.now() < until) {
    await new Promise((r) => setTimeout(r, 400));
    await tick();
    const st = stateOf(pid);
    if (!ALIVE.includes(st.state)) return st.state === "done";
  }
  return false;
}
let stepBusy = null;  // the step being started, so a second click does nothing
async function startStep(profile, i) {
  const step = profile.steps[i];
  const pid = stepProcess(profile, step, i);
  for (const tool of step.first || []) {
    if (!await startProcess(tool)) return;
    if (!await waitEnd(tool, 40)) throw new Error(`${titleOf(tool)} 이(가) 끝나지 않았거나 실패했습니다. ⋯ 에서 로그를 봅니다`);
  }
  if (!upOutside(pid) && !needsStop(pid)) await startProcess(pid);
}
async function guarded(key, fn) {
  if (stepBusy) { toast("앞에서 누른 것을 켜는 중입니다"); return; }
  stepBusy = key;
  render();
  try { await fn(); } finally { stepBusy = null; }
}
async function waitForRecorderRouter() {
  // The recorder subscribes immediately. Let the router finish starting during batch prep.
  if (stateOf("zenohd").state !== "starting") return;
  const until = Date.now() + 8000;
  while (stateOf("zenohd").state === "starting" && Date.now() < until) {
    await new Promise((resolve) => setTimeout(resolve, 400));
    await tick();
  }
  if (stateOf("zenohd").state !== "ready" && !upOutside("zenohd")) {
    throw new Error("로봇 연결이 준비되지 않았습니다. 연결 상태를 확인하거나 녹화기를 따로 켜세요.");
  }
}
async function prepareAll(profile) {  // everything that moves nothing; the arm and the hand stay separate
  const failed = [];
  for (const [i, step] of profile.steps.entries()) {
    if (!step.prepare) continue;
    const pid = stepProcess(profile, step, i);
    if (needsStop(pid) || (upOutside(pid) && !(step.first || []).length)) continue;
    try {
      if (pid === "recorder") await waitForRecorderRouter();
      await startStep(profile, i);
    } catch (error) { failed.push(`${step.title || shortOf(pid)}: ${error.message}`); }
    await tick();
  }
  if (failed.length) toast(`켜지 못한 것이 있습니다\n${failed.join("\n")}`, true);
  else toast("준비를 켰습니다. 팔과 손은 따로 켭니다");
}
function stopItems(pid) {
  const proc = D.processes[pid];
  const items = proc ? [...proc.confirm_stop] : [];
  const dependents = stateOf(pid).dependents || [];
  if (dependents.length) items.push(`이것에 기대는 프로세스가 영향을 받는다: ${dependents.map(titleOf).join(", ")}`);
  return items;
}
async function stopProcess(pid) {
  const items = stopItems(pid);
  if (items.length && !await confirmDialog(`${titleOf(pid)} 끄기`, "Ctrl+C 를 보냅니다.", items, "끄기", true)) return;
  await api(`/api/process/${pid}/stop`, { confirmed: items.length > 0 });
}
async function killProcess(pid) {
  const ok = await confirmDialog(`${titleOf(pid)} 강제 종료`, "창을 닫아 프로세스를 바로 끝냅니다. 정리 동작(Torque OFF 등)이 실행되지 않을 수 있습니다.",
    ["Ctrl+C 로 꺼지지 않는 것을 확인했다"], "강제 종료", true);
  if (ok) await api(`/api/process/${pid}/kill`, {});
}
async function remoteStop(pid, force) {
  const proc = D.processes[pid];
  const items = [...(force ? ["끄기(Ctrl+C)로 꺼지지 않는 것을 확인했다"] : []), ...proc.confirm_stop];
  const verb = force ? "강제 종료" : "끄기";
  const sub = force ? "Robot PC 에 남은 프로세스를 바로 끝냅니다 (SIGKILL)." : "Robot PC 에 남은 프로세스에 Ctrl+C 를 보냅니다.";
  if (items.length && !await confirmDialog(`${proc.title}: Robot PC 에서 ${verb}`, sub, items, verb, true)) return;
  const res = await api(`/api/process/${pid}/remote-stop`, { force, confirmed: items.length > 0 });
  toast(`Robot PC 로 보냈습니다 (${res.signalled}개)`);
}
const needsStop = (pid) => ALIVE.includes(stateOf(pid).state) || Boolean(stateOf(pid).remote_left);
const stillUp = (pid) => (stateOf(pid).remote_left || stateOf(pid).remote_checking ? true : ALIVE.includes(stateOf(pid).state));
function stopOrder(pids, profile) {
  const ordered = profile ? profile.steps.flatMap((s) => s.choices || (s.process ? [s.process] : [])) : [];
  const rank = (pid) => {
    const idx = ordered.indexOf(pid);
    return idx >= 0 ? idx : ordered.length;
  };
  const active = new Set(pids);
  const checkOwners = {};
  for (const pid of pids) {
    const rc = D.processes[pid]?.ready_check;
    if (rc) (checkOwners[rc] ||= []).push(pid);
  }
  // after[b] lists processes that depend on b and must stop before b.
  const after = Object.fromEntries(pids.map((pid) => [pid, new Set()]));
  const indeg = Object.fromEntries(pids.map((pid) => [pid, 0]));
  for (const a of pids) {
    const reqs = D.processes[a]?.requires || [];
    const deps = new Set();
    for (const r of reqs) {
      const id = typeof r === "string" ? r : r.id;
      if (active.has(id) && id !== a) deps.add(id);
      for (const owner of checkOwners[id] || []) {
        if (owner !== a) deps.add(owner);
      }
    }
    for (const b of deps) {
      after[a].add(b);
      indeg[b] += 1;
    }
  }
  const result = [];
  const remaining = new Set(pids);
  while (remaining.size) {
    const ready = [...remaining].filter((pid) => indeg[pid] === 0);
    const pool = ready.length ? ready : [...remaining];
    pool.sort((a, b) => rank(b) - rank(a));
    const pick = pool[0];
    remaining.delete(pick);
    result.push(pick);
    for (const dep of after[pick]) indeg[dep] -= 1;
  }
  return result;
}
async function stopAll() {
  const profile = mainProfile(page === "policy" ? "policy" : "run");
  const running = stopOrder(Object.keys(S.processes).filter(needsStop), profile);
  if (!running.length) { toast("켜져 있는 프로세스가 없습니다"); return; }
  const items = running.flatMap((pid) => (D.processes[pid]?.confirm_stop || []).map((t) => `${titleOf(pid)}: ${t}`));
  if (!items.length) items.push("전부 꺼도 된다");
  if (!await confirmDialog("전체 끄기", `이 순서로 하나씩 끕니다: ${running.map(titleOf).join(" → ")}`, items, "전체 끄기", true)) return;
  for (const pid of running) {
    if (!needsStop(pid)) continue;  // it ended by itself in the meantime
    const left = Boolean(stateOf(pid).remote_left);
    const path = left ? `/api/process/${pid}/remote-stop` : `/api/process/${pid}/stop`;
    try { await api(path, { confirmed: true }); } catch (error) {
      await tick();
      if (!stillUp(pid)) continue;
      toast(`${titleOf(pid)} 을(를) 끄지 못해 여기서 멈춥니다. 나머지는 아직 켜져 있습니다.\n${error.message}`, true);
      return;
    }
    // a remote process counts as off only once its host says so
    const grace = (D.processes[pid]?.stop_grace_s || 10) * 1000 + (D.processes[pid]?.remote ? 12000 : 2000);
    const until = Date.now() + grace;
    while (Date.now() < until) {
      await new Promise((r) => setTimeout(r, 400));
      await tick();
      if (!stillUp(pid)) break;
    }
    if (stillUp(pid)) {
      toast(stateOf(pid).remote_checking
        ? `${titleOf(pid)} 이(가) Robot PC 에서 꺼졌는지 확인하지 못해 여기서 멈춥니다. 나머지는 아직 켜져 있습니다.`
        : `${titleOf(pid)} 이(가) 꺼지지 않아 여기서 멈춥니다. 확인 후 강제 종료하거나 다시 누릅니다.`, true);
      return;
    }
  }
  toast("전부 껐습니다");
}

// ---------- rendering: rows ----------
function rowSub(pid, proc, st) {
  const issue = st.issues && st.issues.length ? st.issues[st.issues.length - 1] : null;
  const left = st.remote_left;
  if (left) {
    if (left.stop_overdue) return ["bad", "Robot PC 에서 꺼지지 않음 · 강제 종료"];
    if (left.stop_sent_at) return ["warn", "Robot PC 에서 끄는 중"];
    return ["bad", "연결 끊김 · Robot PC 에서 아직 도는 중"];
  }
  if (st.state === "failed" && st.remote_unknown) return ["bad", "연결 끊김 · Robot PC 에 닿지 않음"];
  if (st.state === "failed") {
    const why = issue ? (issue.hint || issue.line) : (st.last_line || "");
    return ["bad", `종료 코드 ${st.exit_code ?? "?"}${why ? " · " + why : ""}`];
  }
  if (st.state === "stopping") return ["warn", st.stop_overdue ? "Ctrl+C 에 반응이 없습니다" : "Ctrl+C 를 보냈습니다"];
  if (st.state === "starting") return ["warn", proc && proc.ready ? `기다리는 중: ${proc.ready}` : "켜는 중"];
  if (st.state === "ready") {
    const up = st.started_at ? `켜진 지 ${elapsed(st.started_at)}` : "켜져 있음";
    if (st.stale_config) return ["warn", `${up} · 설정이 바뀜, 다시 켜야 적용`];
    return issue ? ["warn", `${up} · 로그에 문제 ${st.issues.length}건`] : ["", up];
  }
  if (st.state === "done") return ["", ""];
  if (st.blockers && st.blockers.length) return ["warn", st.blockers.join(" / ")];
  return ["", proc ? "" : "설정에 없는 프로세스"];
}
function rowButton(pid, proc, st) {
  if (st.remote_left) {
    return st.remote_left.stop_overdue
      ? `<button class="btn small stop" data-action="remote-kill" data-id="${esc(pid)}">강제 종료</button>`
      : `<button class="btn small danger" data-action="remote-stop" data-id="${esc(pid)}" ${st.remote_left.stop_sent_at ? "disabled" : ""}>끄기</button>`;
  }
  if (!proc && !ALIVE.includes(st.state)) return "";
  if (st.state === "stopping") {
    return st.stop_overdue
      ? `<button class="btn small stop" data-action="kill" data-id="${esc(pid)}">강제 종료</button>`
      : `<button class="btn small" disabled>끄는 중</button>`;
  }
  if (ALIVE.includes(st.state)) return `<button class="btn small danger" data-action="stop" data-id="${esc(pid)}">끄기</button>`;
  const blocked = st.blockers && st.blockers.length;
  if (st.remote_unseen && st.remote_unknown) return `<button class="btn small" data-action="clear" data-id="${esc(pid)}" title="Robot PC 에 남은 것이 없음을 직접 확인했을 때">닫기</button>`;
  const verb = proc.kind === "tool" ? "실행" : "켜기";
  return `<button class="btn small primary" data-action="start" data-id="${esc(pid)}" ${blocked ? "disabled" : ""}>${verb}</button>`;
}
function processRow(pid, num, extra, below) {
  const proc = D.processes[pid];
  const st = stateOf(pid);
  const [subClass, sub] = rowSub(pid, proc, st);
  const bad = st.state === "failed" || st.remote_left;
  const classes = ["row", pid === selected ? "selected" : "", bad ? "failed" : "", extra || ""].join(" ");
  return `<li class="${classes}" data-action="select" data-id="${esc(pid)}" tabindex="0">
    <span class="num">${num ?? ""}</span>
    <span class="title"><span class="dot ${st.remote_left ? "failed" : st.state}"></span><span class="name" title="${esc(proc ? proc.title : pid)}">${esc(proc ? proc.title : pid)}</span>
      ${st.state === "off" ? "" : `<span class="tag ${st.state}">${LABEL[st.state]}</span>`}${optionTags(pid)}</span>
    ${rowButton(pid, proc, st)}
    ${below || ""}${sub ? `<span class="sub ${subClass}">${esc(sub)}</span>` : ""}
  </li>`;
}

const choiceKey = (profile, i) => `hub.choice.${profile.id}:${i}`;
function stepProcess(profile, step, i) {
  // an either-or step shows the one that is running (or left running); otherwise the saved pick
  if (!step.choices) return step.process;
  const busy = step.choices.find((pid) => needsStop(pid) || stateOf(pid).state === "failed");
  if (busy) return busy;
  let saved = null;
  try { saved = localStorage.getItem(choiceKey(profile, i)); } catch { /* storage blocked */ }
  return step.choices.includes(saved) ? saved : step.process;
}
function shortLabels(titles) {
  // "팔 bringup 손목 90° (…)" / "팔 bringup 순정 (…)" -> "손목 90°" / "순정" (full title on hover)
  let n = 0;
  while (titles.every((t) => t[n] !== undefined && t[n] === titles[0][n])) n += 1;
  n = titles[0].lastIndexOf(" ", n) + 1;
  return titles.map((t) => t.slice(n).replace(/\s*\([^)]*\)$/, "") || t);
}
function noteKey(profile, i) { return `${S.session}:${profile.id}:${i}`; }  // checked again every session
function noteRow(profile, step, i, num, isNext) {
  const key = noteKey(profile, i);
  const checked = Boolean(notesDone()[key]);
  const ikey = `note:${profile.id}:${i}`;
  return `<li class="row note ${checked ? "checked" : ""} ${isNext ? "next" : ""}"><span class="num">${num}</span>
    <div class="note-body"><div class="note-line"><label><input type="checkbox" data-note="${esc(key)}" ${checked ? "checked" : ""}><span>${esc(step.note)}</span></label>
    ${step.detail ? infoButton(ikey) : ""}</div>${step.detail ? infoBody(ikey, step.detail) : ""}</div></li>`;
}
// The other lists (under 세부 도구): every step in order, with the log beside it.
function renderProfile(profile) {
  const pkey = `profile:${profile.id}`;
  setHTML($("profile-tabs"), `<a href="#tools" data-page="tools">◂ 세부 도구</a><h1>${esc(profile.title)}</h1>${profile.help ? infoButton(pkey) : ""}`);
  let nextFound = false;
  let num = 0;
  const html = profile.steps.map((step, i) => {
    if (step.section !== undefined) return `<li class="section">${esc(step.section)}</li>`;
    num += 1;
    if (step.note !== undefined) {
      const isNext = !nextFound && !notesDone()[noteKey(profile, i)];
      if (isNext) nextFound = true;
      return noteRow(profile, step, i, num, isNext);
    }
    const pid = stepProcess(profile, step, i);
    const state = stateOf(pid).state;
    const isNext = !nextFound && !["ready", "done"].includes(state);
    if (isNext) nextFound = true;
    let below = "";
    if (step.choices) {
      const locked = step.choices.some((c) => needsStop(c));
      const titles = step.choices.map(titleOf);
      const labels = shortLabels(titles);
      below = `<span class="choices">${step.choices.map((c, k) => `<button class="${c === pid ? "on" : ""}"
        data-action="choose" data-key="${esc(choiceKey(profile, i))}" data-id="${esc(c)}" title="${esc(titles[k])}"
        ${locked ? "disabled" : ""}>${esc(labels[k])}</button>`).join("")}</span>`;
    }
    return processRow(pid, num, isNext && state !== "starting" ? "next" : "", below);
  }).join("");
  setHTML($("steps"), (profile.help && openKeys.has(pkey) ? `<li class="profile-help">${infoBody(pkey, profile.help)}</li>` : "") + html);
}

// ---------- rendering: the main lists (수집, 모델 실행) ----------
function sections(profile) {  // [{title, steps: [[step, index]]}]
  const out = [];
  profile.steps.forEach((step, i) => {
    if (step.section !== undefined) out.push({ title: step.section, steps: [] });
    else {
      if (!out.length) out.push({ title: "켜기", steps: [] });
      out[out.length - 1].steps.push([step, i]);
    }
  });
  return out.filter((s) => s.steps.length);
}
function mainRow(profile, step, i, num, isNext) {
  const pid = stepProcess(profile, step, i);
  const proc = D.processes[pid];
  const st = stateOf(pid);
  const key = `${profile.id}:${i}`;
  const outside = upOutside(pid);
  const tool = (step.first || []).find((t) => ALIVE.includes(stateOf(t).state) || stateOf(t).state === "failed" || stateOf(t).issues.length);
  let [cls, sub] = rowSub(pid, proc, st);
  const busy = stepBusy === key;
  if (st.state === "off" && !st.remote_left) {
    // not started yet: what it waits for is information, not a warning
    if (cls === "warn") cls = "";
    if (outside) sub = "이미 켜져 있음";
    else if (!sub) sub = step.sub || (step.choices ? proc.short : "");
  }
  if (st.state === "done") sub = `${clock(st.started_at)} 에 끝남`;
  if (tool && !st.remote_left && st.state !== "failed" && (needsStop(pid) || outside || stateOf(tool).state !== "done")) {
    const t = stateOf(tool);
    const issue = t.issues[t.issues.length - 1];
    if (ALIVE.includes(t.state)) [cls, sub] = ["", `${titleOf(tool)} 중`];
    else if (issue || t.state === "failed") [cls, sub] = [t.state === "failed" ? "bad" : "warn", `${titleOf(tool)}: ${issue ? issue.hint || issue.line : "실패"}`];
  }
  const live = ALIVE.includes(st.state);
  const hasDry = proc.flags.some((f) => f.id === DRY);
  const tags = `${st.state === "off" || st.state === "done" ? "" : `<span class="tag ${st.state}">${LABEL[st.state]}</span>`}${
    live && hasDry && !activeFlags(pid).includes(DRY) ? '<span class="tag">실동작</span>' : ""}${optionTags(pid)}`;
  let button;
  if (outside) button = '<button class="btn small" disabled>켜짐</button>';
  else if (busy) button = '<button class="btn small" disabled>켜는 중</button>';
  else if (needsStop(pid) || (st.remote_unseen && st.remote_unknown)) button = rowButton(pid, proc, st);
  else {
    const blocked = st.blockers.length || (step.first || []).some((t) => stateOf(t).blockers.length);
    button = `<button class="btn small ${isNext ? "primary" : ""}" data-action="step" data-profile="${esc(profile.id)}" data-id="${i}"
      ${blocked || stepBusy ? "disabled" : ""}>${proc.kind === "tool" ? (["done", "failed"].includes(st.state) ? "다시 실행" : "실행") : "켜기"}</button>`;
  }
  const dot = st.remote_left ? "failed" : outside ? "ready" : st.state;
  const bad = st.state === "failed" || st.remote_left;
  return `<div class="mrow ${isNext ? "next" : ""} ${bad ? "failed" : ""}"><span class="num">${num}</span><span class="dot ${dot}"></span>
    <span class="t"><b title="${esc(proc.title)}">${esc(step.title || proc.short)}</b>${tags}${sub ? `<small class="${cls}">${esc(sub)}</small>` : ""}</span>
    ${button}<button class="btn small dots" data-action="more" data-id="${esc(key)}" aria-expanded="${openRow === key}" aria-label="${esc(step.title || proc.short)} 옵션과 설명" title="옵션 · 로그 · 설명">⋯</button></div>`;
}
function flagControls(pid, alive) {
  const proc = D.processes[pid];
  const flags = activeFlags(pid);
  const permissions = policyPermissions(pid, flags);
  const groups = [...new Set(proc.flags.map((f) => f.group).filter(Boolean))];
  return groups.map((group) => `<label>${esc(group)}
      <select data-flag-group="${esc(group)}" data-pid="${esc(pid)}" ${alive ? "disabled" : ""}>${proc.flags.filter((f) => f.group === group).map((f) =>
        `<option value="${esc(f.id)}" ${flags.includes(f.id) ? "selected" : ""}>${esc(f.label)}</option>`).join("")}</select></label>`).join("")
    + proc.flags.filter((f) => !f.group && f.id !== DRY
      && (!permissions || !OUTPUT_FLAGS.includes(f.id) || permissions.includes(f.id))).map((f) =>
      `<label><input type="checkbox" data-flag="${esc(f.id)}" data-pid="${esc(pid)}" ${flags.includes(f.id) ? "checked" : ""} ${alive ? "disabled" : ""}>${esc(f.label)}</label>`).join("");
}
function commandText(pid) {
  const proc = D.processes[pid];
  const flags = activeFlags(pid);
  const args = proc.flags.filter((f) => flags.includes(f.id) && f.arg).map((f) => f.arg).join(" ");
  return [...proc.env_lines, proc.cmd + (args ? " " + args : "")].join("\n");
}
function mainOptions(profile, step, i) {
  const key = `${profile.id}:${i}`;
  if (openRow !== key) return "";
  const pid = stepProcess(profile, step, i);
  const proc = D.processes[pid];
  const st = stateOf(pid);
  const alive = ALIVE.includes(st.state);
  const choices = step.choices ? `<label>종류 <select data-choice="${esc(choiceKey(profile, i))}" ${step.choices.some(needsStop) ? "disabled" : ""}>${
    step.choices.map((c) => `<option value="${esc(c)}" ${c === pid ? "selected" : ""}>${esc(shortOf(c))}</option>`).join("")}</select></label>` : "";
  const controls = choices + flagControls(pid, alive);
  const issues = [...(step.first || []), pid].flatMap((p) => stateOf(p).issues).slice(-3);
  return `<div class="opt">${controls ? `<div class="flags">${controls}</div>${alive && proc.flags.length ? '<p class="muted">옵션은 끈 뒤에 바꿀 수 있습니다.</p>' : ""}` : ""}
    ${issues.length ? `<ul class="opt-issues">${issues.map((x) => `<li><code>${esc(x.line)}</code>${x.hint ? `<div>→ ${esc(x.hint)}</div>` : ""}</li>`).join("")}</ul>` : ""}
    <div class="chips">${[...(step.first || []), pid].map((p) => `<button class="btn small" data-action="log" data-id="${esc(p)}">${step.first ? `${esc(titleOf(p))} ` : ""}로그</button>`).join("")}
      ${["done", "failed"].includes(st.state) ? `<button class="btn small" data-action="clear" data-id="${esc(pid)}">결과 지우기</button>` : ""}</div>
    ${proc.help ? more(`help:${pid}`, "설명", `<p class="help">${esc(proc.help)}</p>`) : ""}
    ${more(`cmd:${pid}`, "명령", `<pre>${esc(commandText(pid))}</pre>`)}</div>`;
}
// Each row has its own slot: a row that counts seconds must not redraw (and close) the menu of another.
function renderMain(root, profile) {
  if (!profile) { setHTML(root, '<div class="panel empty muted">설정에 실행표(profiles)가 없습니다. 세부 도구의 전체 목록을 씁니다.</div>'); return; }
  const parts = sections(profile);
  const slot = (i) => `${profile.id}-${i}`;
  setHTML(root, parts.map((part, k) => {
    const notes = part.steps.every(([step]) => step.note !== undefined);
    return `<section class="pan"><header><h2>${esc(part.title)}</h2>${notes ? `<div class="notes" id="notes-${profile.id}-${k}"></div>` : ""}
        ${part.steps.some(([step]) => step.prepare) ? `<span class="right" id="prep-${profile.id}"></span>` : ""}</header>
      ${notes ? "" : part.steps.map(([, i]) => `<div id="row-${slot(i)}"></div><div id="opt-${slot(i)}"></div>`).join("")}</section>`;
  }).join(""));
  const done = notesDone();
  let nextFound = false;
  let num = 0;
  parts.forEach((part, k) => {
    const notes = $(`notes-${profile.id}-${k}`);
    if (notes) {
      setHTML(notes, part.steps.map(([step, i]) => `<label title="${esc(step.detail)}"><input type="checkbox" data-note="${esc(noteKey(profile, i))}"
        ${done[noteKey(profile, i)] ? "checked" : ""}>${esc(step.note)}</label>`).join(""));
      return;
    }
    for (const [step, i] of part.steps) {
      if (step.note !== undefined) {
        setHTML($(`row-${slot(i)}`), `<ol class="steps inset">${noteRow(profile, step, i, "", false)}</ol>`);
        continue;
      }
      if (!step.optional) num += 1;
      const pid = stepProcess(profile, step, i);
      const up = ["ready", "done"].includes(stateOf(pid).state) || upOutside(pid);
      const isNext = !step.optional && !nextFound && !up;
      if (isNext) nextFound = true;
      setHTML($(`row-${slot(i)}`), mainRow(profile, step, i, step.optional ? "" : num, isNext && stateOf(pid).state !== "starting"));
      setHTML($(`opt-${slot(i)}`), mainOptions(profile, step, i));
    }
  });
  const prep = $(`prep-${profile.id}`);
  if (prep) {
    const waiting = profile.steps.some((step, i) => { if (!step.prepare) return false; const pid = stepProcess(profile, step, i); return !needsStop(pid) && !upOutside(pid); });
    const names = profile.steps.filter((x) => x.prepare).map((x) => x.title || shortOf(x.process)).join(", ");
    setHTML(prep, `<button class="btn small" data-action="prepare" data-id="${esc(profile.id)}" title="${esc(names)}. 움직이는 것은 켜지 않습니다"
      ${waiting && !stepBusy ? "" : "disabled"}>${stepBusy === "prepare" ? "켜는 중" : waiting ? "준비 시작" : "준비됨"}</button>`);
  }
}
function deviceChips() {
  return Object.values(D.devices).map((d) => {
    const st = devState(d.id);
    return `<button class="chip" data-page-go="device" data-id="${esc(d.id)}" title="${esc(st.summary || LEVEL_LABEL[st.level])}"><span class="dot ${st.level}"></span>${esc(d.title)}</button>`;
  }).join("");
}
function renderRun() {
  const profile = mainProfile("run");
  setHTML($("run-title"), `<h1>${esc(profile ? profile.title : "수집")}</h1>`);
  setHTML($("run-chips"), deviceChips());
  renderMain($("run-body"), profile);
}

// ---------- rendering: alerts ----------
// On top of every page: only what stops the work or loses data, one line per cause.
function alerts() {
  const out = new Map();
  const add = (key, item) => {
    const old = out.get(key);
    if (old) { old.count += item.count || 1; return; }
    out.set(key, { count: 1, ...item });
  };
  const failed = Object.keys(S.processes).filter((pid) => stateOf(pid).state === "failed" || stateOf(pid).remote_left);
  for (const pid of failed) {
    const st = stateOf(pid);
    const issue = st.issues[st.issues.length - 1];
    add(`p:${pid}`, { title: titleOf(pid), text: st.remote_left || st.remote_unknown ? rowSub(pid, D.processes[pid], st)[1]
      : `오류로 끝남${issue ? " · " + (issue.hint || issue.line) : ""}`, pid, run: st.run, clear: st.state === "failed" && !st.remote_left });
  }
  for (const [pid, st] of Object.entries(S.processes)) {  // what a running recorder says right now
    if (!ALIVE.includes(st.state) || !st.streams) continue;
    const lost = Object.values(D.devices).filter((d) => d.recorder_stream.some((n) => st.streams[n] && ["error", "stale"].includes(st.streams[n].status)));
    if (lost.length) add(`s:${pid}`, { title: "녹화기에 안 들어오는 것", text: lost.map((d) => d.title).join(", "), pid, run: st.run, streams: true });
  }
  for (const e of S.problems || []) {
    if (e.level !== "bad" || S.time - e.t > ALERT_S) continue;
    const { pid, check } = e.data;
    if (pid && (failed.includes(pid) || !ALIVE.includes(stateOf(pid).state))) continue;  // shown above, or turned off since
    if (pid && out.has(`s:${pid}`) && stateOf(pid).streams) continue;
    if (check) {
      if ((S.checks[check] || {}).ok) continue;  // back again
      const owner = Object.values(D.processes).filter((p) => p.ready_check === check);
      const needed = Object.values(D.processes).some((p) => ALIVE.includes(stateOf(p.id).state) && p.requires.some((r) => r.id === check));
      if (owner.length && !needed) continue;  // it was turned off on purpose
    }
    const dev = e.dev && D.devices[e.dev];
    add(`e:${e.dev}:${e.text}`, { title: dev ? dev.title : "기타", text: e.text + (e.data.hint ? ` · ${e.data.hint}` : ""), pid, run: e.data.run, dev: e.dev, count: e.data.count || 1 });
  }
  return [...out.values()];
}
function renderAlerts(list) {
  const shown = page === "logs" ? [] : list.slice(0, 3);
  $("alerts").hidden = !shown.length;
  setHTML($("alerts"), shown.map((a) => `<div class="alert"><span class="dot bad"></span><span class="t"><b>${esc(a.title)}</b> ${esc(a.text)}${a.count > 1 ? ` <span class="muted">×${a.count}</span>` : ""}</span>
    ${a.pid ? `<button class="btn small" data-action="log" data-id="${esc(a.pid)}" data-run="${esc(a.run || "")}">로그</button>` : a.dev ? `<button class="btn small" data-page-go="device" data-id="${esc(a.dev)}">장비</button>` : ""}
    ${a.clear ? `<button class="btn small" data-action="clear" data-id="${esc(a.pid)}">닫기</button>` : ""}</div>`).join("")
    + (list.length > shown.length && shown.length ? `<a href="#logs" data-page="logs">그 외 ${list.length - shown.length}건 ▸</a>` : ""));
}

function renderTools() {
  const others = D.profiles.filter((p) => p !== mainProfile("run") && p !== mainProfile("policy"));
  const dry = Object.values(D.processes).filter((p) => p.flags.some((f) => f.id === DRY));
  const fakes = Object.values(D.processes).filter((p) => p.trial);
  const trial = (p, isDry) => {
    const st = stateOf(p.id);
    const real = isDry && needsStop(p.id) && !activeFlags(p.id).includes(DRY);
    const [cls, sub] = real ? ["", "지금 실동작으로 켜져 있음"] : rowSub(p.id, p, st);
    const button = real ? "" : needsStop(p.id) || st.remote_unseen ? rowButton(p.id, p, st)
      : `<button class="btn small" data-action="${isDry ? "trial" : "start"}" data-id="${esc(p.id)}" ${st.blockers.length ? "disabled" : ""}>켜기</button>`;
    return `<div class="mrow"><span class="num"></span><span class="dot ${st.state}"></span><span class="t"><b>${esc(p.short)}</b>${isDry ? '<span class="tag">dry-run</span>' : ""}
      ${sub ? `<small class="${cls === "bad" ? "bad" : ""}">${esc(sub)}</small>` : ""}</span>${button}
      <button class="btn small" data-action="log" data-id="${esc(p.id)}">로그</button></div>`;
  };
  setHTML($("page-tools"), `<header class="bar"><h1>세부 도구</h1><span class="muted">매번 쓰지 않는 기능</span></header>
    <section class="pan"><header><h2>다른 실행표</h2></header><div class="pad chips">${others.map((p) =>
      `<button class="btn small" data-page-go="profile" data-id="${esc(p.id)}">${esc(p.title)}</button>`).join("") || '<span class="muted">없음</span>'}</div></section>
    ${dry.length || fakes.length ? `<section class="pan"><header><h2>시험 실행</h2><span class="muted">실제 장비 없이 확인할 때</span></header>
      ${dry.map((p) => trial(p, true)).join("")}${fakes.map((p) => trial(p, false)).join("")}</section>` : ""}
    <section class="pan"><header><h2>전체 목록</h2></header><div class="pad chips"><button class="btn small" data-page-go="all">프로세스와 도구 전부 보기</button>
      <span class="muted">명령 입력이 필요한 도구, 설정에서 빠진 프로세스도 여기 있습니다</span></div></section>`);
}

function renderAll() {
  const orphans = Object.keys(S.processes).filter((pid) => !D.processes[pid]);
  let html = D.groups.map((group) => `<div class="group"><h2>${esc(group)}</h2><ol class="steps">${
    Object.values(D.processes).filter((p) => p.group === group).map((p) => processRow(p.id)).join("")}</ol></div>`).join("");
  if (orphans.length) {
    html += `<div class="group"><h2>설정에 없지만 돌고 있음</h2><ol class="steps">${orphans.map((pid) => processRow(pid)).join("")}</ol></div>`;
  }
  setHTML($("groups"), html);
}

// ---------- rendering: detail ----------
function select(pid) {
  if (selected === pid) return;
  selected = pid;
  log.pid = pid; log.run = null; log.offset = 0; log.chosen = ""; log.runsFor = null;
  const proc = D.processes[pid];
  $("detail").innerHTML = `<div class="panel detail-card">
    <div id="d-top"></div>
    <div class="log-head"><h3>로그</h3>
      <select id="run-select" aria-label="볼 실행"></select>
      <label class="right"><input type="checkbox" id="follow" checked>새 줄 따라가기</label></div>
    <pre class="log" id="log" tabindex="0"></pre>
    <form class="input-row" id="input-form" ${proc && proc.input ? "" : "hidden"}>
      <input type="text" id="input-text" placeholder="프로세스에 보낼 한 줄 (비워 두면 Enter 만)" autocomplete="off">
      <button class="btn small primary">보내기</button></form>
  </div>`;
  $("detail")._html = null;
  render();
  pollLog();
}
function renderDetail() {
  if (!selected || !$("d-top")) {
    setHTML($("detail"), '<div class="panel empty muted">항목을 누르면 로그가 나옵니다.</div>');
    return;
  }
  const pid = selected;
  const proc = D.processes[pid];
  const st = stateOf(pid);
  const alive = ALIVE.includes(st.state);
  const meta = [];
  if (proc) meta.push(proc.where);
  if (st.started_at && st.state !== "off") meta.push(alive ? `켜진 지 ${elapsed(st.started_at)}` : `시작 ${new Date(st.started_at * 1000).toLocaleTimeString("ko-KR")}`);
  if (st.exit_code !== null && st.exit_code !== undefined) meta.push(`종료 코드 ${st.exit_code}`);

  let html = `<div class="detail-top"><span class="dot ${st.state}"></span><h2>${esc(proc ? proc.title : pid)}</h2>
    <span class="tag ${st.state}">${LABEL[st.state]}</span>${alive ? optionTags(pid) : ""}<code class="right muted">${esc(pid)}</code></div>
    <div class="meta">${meta.map((m) => `<span>${esc(m)}</span>`).join("")}</div>`;
  if (!proc) html += '<div class="notice warn">설정 파일에서 빠진 프로세스입니다. 아직 돌고 있어서 끌 수 있게 남겨 두었습니다.</div>';
  const left = st.remote_left;
  if (left) {
    html += `<div class="notice bad"><b>연결이 끊긴 뒤에도 Robot PC 에서 돌고 있습니다 (${left.count}개)</b>
      <ul>${left.procs.map((c) => `<li class="mono">${esc(c)}</li>`).join("")}</ul></div>`;
  } else if (st.state === "failed" && st.remote_unknown) {
    html += `<div class="notice bad">Robot PC 에 닿지 않아 남아 있는지 모릅니다 (${esc(st.remote_unknown)})</div>`;
  }
  if (!alive && st.blockers && st.blockers.length) {
    html += `<div class="notice warn"><b>지금은 켤 수 없습니다</b><ul>${st.blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>`;
  }
  if (st.state === "starting" && proc && proc.ready) html += `<div class="notice warn">준비 조건: ${esc(proc.ready)}</div>`;
  if (st.stale_config) html += '<div class="notice warn">설정 파일의 명령이 켤 때와 달라졌습니다. 껐다 켜야 적용됩니다.</div>';
  if (st.state === "stopping" && st.stop_overdue) html += '<div class="notice bad">Ctrl+C 를 보냈지만 끝나지 않았습니다. 로그를 보고, 필요하면 강제 종료합니다.</div>';
  if (proc && proc.flags.length) html += `<div class="flags">${flagControls(pid, alive)}</div>`;
  const buttons = [];
  const verb = proc && proc.kind === "tool" ? "실행" : "켜기";
  if (left) {
    buttons.push(`<button class="btn danger" data-action="remote-stop" data-id="${esc(pid)}" ${left.stop_sent_at && !left.stop_overdue ? "disabled" : ""}>Robot PC 에서 끄기 (Ctrl+C)</button>`);
    if (left.stop_sent_at) buttons.push(`<button class="btn stop" data-action="remote-kill" data-id="${esc(pid)}">강제 종료</button>`);
  }
  if (proc && !alive && !left) buttons.push(`<button class="btn primary" data-action="start" data-id="${esc(pid)}" ${st.blockers.length ? "disabled" : ""}>${st.state === "off" ? verb : "다시 " + verb}</button>`);
  if (alive) buttons.push(`<button class="btn danger" data-action="stop" data-id="${esc(pid)}">${st.state === "stopping" ? "Ctrl+C 다시 보내기" : "끄기 (Ctrl+C)"}</button>`);
  if (st.state === "stopping") buttons.push(`<button class="btn stop" data-action="kill" data-id="${esc(pid)}">강제 종료</button>`);
  if (["done", "failed"].includes(st.state)) buttons.push(`<button class="btn" data-action="clear" data-id="${esc(pid)}">닫기</button>`);
  html += `<div class="actions">${buttons.join("")}</div>`;

  if (st.issues && st.issues.length) {
    html += `<div class="issues"><h3>로그에서 찾은 문제 ${st.issues.length}건 (최근 것이 아래)</h3><ul>${st.issues.map((issue) =>
      `<li><div class="line">${esc(issue.line)}${issue.count > 1 ? ` <b>×${issue.count}</b>` : ""}</div>${issue.hint ? `<div class="hint">${esc(issue.hint)}</div>` : ""}</li>`).join("")}</ul></div>`;
  }
  if (proc) {
    const related = [];
    if (proc.requires.length) related.push(`먼저 필요: ${proc.requires.map((r) => r.title).join(", ")}`);
    if (proc.conflicts.length) related.push(`같이 켤 수 없음: ${proc.conflicts.map((r) => r.title).join(", ")}`);
    if (proc.help) html += more("detail:help", "설명", `<p class="help">${esc(proc.help)}</p>`);
    html += `<details class="more" data-key="detail:cmd" ${openAttr("detail:cmd")}><summary>명령</summary><pre>${esc(commandText(pid))}</pre>
      ${st.command ? `<pre title="실제로 창에서 실행된 한 줄">${esc(st.command)}</pre>` : ""}
      ${related.length ? `<p class="muted" style="margin-top:6px">${esc(related.join(" · "))}</p>` : ""}
      <p class="muted" style="margin-top:6px">터미널: <code>${esc(D.attach)}</code> 후 <code>Ctrl+b w</code></p></details>`;
  }
  setHTML($("d-top"), html);
}

// ---------- rendering: frame ----------
function renderNav() {
  const on = { profile: "tools", all: "tools" }[page] || page;
  document.querySelectorAll("#nav > a").forEach((a) => a.classList.toggle("on", a.dataset.page === on));
  const list = alerts();
  setHTML(document.querySelector('#nav > a[data-page="logs"]'), `로그${list.length ? `<span class="count">${list.length}</span>` : ""}`);
  renderAlerts(list);
  document.title = list.length ? `(${list.length}) Control Hub` : "Control Hub";
  const error = $("config-error");
  error.hidden = !S.config_error;
  error.textContent = S.config_error ? `설정 파일 오류 (이전 설정으로 동작 중)\n${S.config_error}` : "";
}
function checkDot(r) {
  if (r.ok === null || r.ok === undefined) return "wait";
  if (!r.ok) return "bad";
  return r.warn ? "warn" : "ok";
}
// ---------- rendering: devices ----------
function deviceLine(d) {
  const st = devState(d.id);
  if (st.summary) return st.summary;
  for (const cid of d.checks) {
    const r = S.checks[cid];
    if (r && r.ok) return r.info && r.info.ms !== undefined ? `${D.checks[cid].title} ${r.info.ms} ms` : r.detail;
  }
  const alive = [...d.processes, ...d.tools].filter((pid) => ALIVE.includes(stateOf(pid).state));
  return alive.length ? alive.map(titleOf).join(", ") : LEVEL_LABEL[st.level];
}
function problemRow(e) {
  const dev = e.dev ? D.devices[e.dev] : null;
  const tool = dev && dev.tools[0];
  let open = "";
  if (e.data.incident) open = `data-action="incident" data-id="${esc(e.data.incident)}"`;
  else if (e.data.pid) open = `data-action="jump" data-id="${esc(e.data.pid)}" data-run="${esc(e.data.run || "")}"`;
  return `<li class="problem ${e.level}" ${open}><span class="time">${clock(e.t)}</span>
    <span class="dev">${esc(dev ? dev.title : "기타")}</span>
    <span class="text">${esc(e.text)}${e.data.count > 1 ? ` <b>×${e.data.count}</b>` : ""}${e.data.hint ? `<small>→ ${esc(e.data.hint)}</small>` : ""}</span>
    ${tool && e.level === "bad" ? `<button class="btn small" data-action="start" data-id="${tool}">▸ ${esc(titleOf(tool))}</button>` : ""}</li>`;
}
function checkCard(cid) {
  const c = D.checks[cid];
  const r = S.checks[cid] || { ok: null, detail: "확인 중", info: {} };
  const info = Object.entries(r.info || {}).filter(([k, v]) => INFO_LABEL[k] && v !== null && v !== "" && !(Array.isArray(v) && !v.length));
  const link = c.link && r.ok ? ` <a href="${esc(c.target)}" target="_blank" rel="noopener">${esc(c.link)}</a>` : "";
  return `<div class="check-card ${checkDot(r)}"><div class="check-head"><span class="dot ${checkDot(r)}"></span><b>${esc(c.title)}</b>
      <span class="muted">${esc(r.detail || "")}</span>${link}</div>
    ${info.length ? `<dl>${info.map(([k, v]) => `<dt>${INFO_LABEL[k]}</dt><dd>${esc(infoValue(k, v))}</dd>`).join("")}</dl>` : ""}
    ${r.warn ? `<div class="notice warn">${esc(r.warn)}</div>` : ""}
    ${r.ok === false && c.help ? more(`check:${cid}`, "해결 방법", `<p class="help">${esc(c.help)}</p>`) : ""}</div>`;
}
function toolResult(result) {
  if (!result) return '<p class="muted">아직 이 장치의 확인 도구를 돌리지 않았습니다.</p>';
  return `<div class="meta"><span>${esc(titleOf(result.pid))}</span><span>${clock(result.t)}</span>
    <span>종료 코드 ${result.exit_code ?? "?"}</span></div><pre class="tool-out">${esc(result.tail)}</pre>`;
}
function motorCell(index, d, table, fromLog) {
  const m = table ? table.motors[index] : null;
  const seen = fromLog[index];
  let cls = "";
  if (m && m.responded) cls = m.hw_err ? "bad" : m.temp >= MOTOR_HOT_C ? "warn" : "ok";
  if ((m && m.responded === false) || seen) cls = "bad";
  const lines = [];
  if (m && m.responded) {
    lines.push([[m.pos, "°"], [m.temp, "°C"], [m.volt, " V"]].filter(([v]) => v !== null)
      .map(([v, unit]) => v + unit).join(" · "));
  }
  if (m && m.hw_err) lines.push(`오류 비트 ${m.hw_err}`);
  if (m && m.responded === false) lines.push("응답 없음");
  if (seen) lines.push(`${clock(seen.t)} ${seen.text}`);
  return `<td class="motor ${cls}"><div class="mid">ID ${esc(m ? m.id : index)}</div>
    <div class="joint">${esc(d.joints[index] || "")}</div>${lines.map((l) => `<div>${esc(l)}</div>`).join("")}</td>`;
}
function motorTable(d, st) {
  const result = st.check;
  const table = result && result.table;
  const tool = d.tools[0];
  const rows = FINGERS.map(([finger, start]) =>
    `<tr><th>${finger}</th>${[0, 1, 2, 3].map((k) => motorCell(start + k, d, table, st.motors || {})).join("")}</tr>`).join("");
  const how = tool ? `"${titleOf(tool)}" 실행 후 채워짐` : "";
  return `<div class="panel-head"><h2>모터</h2>
      <span class="muted">${table ? `${esc(titleOf(result.pid))} ${clock(result.t)} 결과` : esc(how)}</span></div>
    <table class="motors">${rows}</table>
    ${result && !table ? toolResult(result) : ""}`;
}
async function loadDevEvents(id) {
  if (devEvents.busy || !S.session) return;
  devEvents.busy = true;
  try {
    const { events } = await api(`/api/sessions/${S.session}/events?limit=50&dev=${encodeURIComponent(id)}`);
    Object.assign(devEvents, { id, list: events.reverse(), at: Date.now() });
    render();
  } catch { /* shown as empty; the state poll reports a lost connection */ } finally { devEvents.busy = false; }
}
function deviceBody(d) {
  const st = devState(d.id);
  if (devEvents.id !== d.id || Date.now() - devEvents.at > 3000) loadDevEvents(d.id);
  const events = devEvents.id === d.id ? devEvents.list.filter((e) => e.level !== "info") : [];
  const procs = [...d.processes, ...d.tools];
  return `${d.help ? `<p class="help">${esc(d.help)}</p>` : ""}${d.checks.map(checkCard).join("")}
    ${d.kind === "leap" ? motorTable(d, st) : st.check ? `<div class="panel-head"><h2>마지막 확인 결과</h2></div>${toolResult(st.check)}` : ""}
    ${procs.length ? `<div class="panel-head"><h2>프로세스와 도구</h2><button class="btn small right" data-action="devlog" data-id="${esc(d.id)}">로그 보기</button></div>
      <ol class="steps">${procs.map((pid) => processRow(pid)).join("")}</ol>`
      : `<div><button class="btn small" data-action="devlog" data-id="${esc(d.id)}">로그 보기</button></div>`}
    ${events.length ? `<div class="panel-head"><h2>이 세션의 문제</h2></div><ul class="problems">${events.map(problemRow).join("")}</ul>` : ""}`;
}
function renderDevices() {
  const list = Object.values(D.devices);
  const root = $("page-device");
  setHTML(root, `<header class="bar"><h1>장비</h1><span class="muted" id="dev-count"></span></header>
    <section class="pan">${list.map((d) => `<div id="dev-${d.id}"></div><div id="devbody-${d.id}" class="dev-body" hidden></div>`).join("")}</section>
    <section class="pan"><div id="dev-scan"></div></section>`);
  const fine = list.filter((d) => ["ok", "idle"].includes(devState(d.id).level)).length;
  $("dev-count").textContent = fine === list.length ? `${fine}개 모두 정상` : `${fine}개 정상 · ${list.length - fine}개 확인 필요`;
  for (const d of list) {
    const st = devState(d.id);
    const open = pageArg === d.id;
    setHTML($(`dev-${d.id}`), `<button class="dev-row" data-page-go="device" data-id="${open ? "" : esc(d.id)}" aria-expanded="${open}">
      <span class="dot ${st.level}"></span><b>${esc(d.title)}</b><span class="${["bad", "warn"].includes(st.level) ? st.level : "muted"}">${esc(deviceLine(d))}</span></button>`);
    const body = $(`devbody-${d.id}`);
    body.hidden = !open;
    if (open) setHTML(body, deviceBody(d));
  }
  setHTML($("dev-scan"), scanTable());
}
function scanTable() {
  const scan = S.scan || { devices: [], misplaced: [] };
  const rows = scan.devices.map((u) => `<tr><td><b>${esc(u.label || u.product || u.usb_id)}</b>
      <div class="muted">${esc([u.manufacturer, u.product].filter(Boolean).join(" "))}</div></td>
    <td class="mono">${esc(u.usb_id)}</td><td class="mono">${esc(u.serial)}</td>
    <td>${u.speed_mbps ? `${u.speed_mbps} Mbps` : ""}</td>
    <td class="mono">${esc([...u.ttys, ...u.videos].join(", "))}${u.by_id.length ? `<div class="muted">${esc(u.by_id.join(", "))}</div>` : ""}</td>
    <td class="mono">${esc(u.bus_path)}</td></tr>`).join("");
  return `<div class="pad">${scan.misplaced.map((m) => `<div class="notice warn">${esc(m.text)} (설정: ${esc(m.expected)})</div>`).join("")}
    ${more("scan", `꽂힌 USB 전체 보기 (${scan.devices.length})`, `<table><tr><th>장치</th><th>vendor:product</th><th>시리얼</th><th>속도</th><th>포트</th><th>버스</th></tr>
      ${rows || '<tr><td colspan="6" class="muted">USB 장치가 없습니다</td></tr>'}</table>`)}</div>`;
}

// ---------- rendering: session log and incidents ----------
async function loadLogs(force) {
  if (logsView.busy || (!force && Date.now() - logsView.loadedAt < 3000)) return;
  logsView.busy = true;
  try {
    const { current, sessions } = await api("/api/sessions");
    if (!sessions.some((s) => s.id === logsView.sid)) logsView.sid = current;
    const sid = logsView.sid;
    const query = new URLSearchParams();
    if (logsView.dev) query.set("dev", logsView.dev);
    query.set("limit", "2000");
    const [{ events }, { incidents }] = await Promise.all([
      api(`/api/sessions/${sid}/events?${query}`), api(`/api/sessions/${sid}/incidents`)]);
    Object.assign(logsView, { sessions, events: events.reverse(), incidents });
    // an incident's files only change while its logs are still being collected (30 s)
    const open = incidents.find((i) => i.id === logsView.incident);
    if (!open) Object.assign(logsView, { detail: null, detailFor: null });
    else if (logsView.detailFor !== open.id || Date.now() / 1000 - open.t < INCIDENT_FILLING_S) {
      logsView.detail = await api(`/api/sessions/${sid}/incidents/${encodeURIComponent(open.id)}`);
      logsView.detailFor = open.id;
    }
  } catch (error) { toast(error.message, true); } finally {
    Object.assign(logsView, { busy: false, loadedAt: Date.now() });
  }
  render();
}
function incidentView() {
  const detail = logsView.detail;
  if (!detail) return '<div class="panel empty muted">사고를 누르면 내용이 여기에 나옵니다.</div>';
  const names = Object.keys(detail.files);
  if (!names.includes(logsView.file)) logsView.file = names[0] || null;
  const href = `/api/sessions/${logsView.sid}/export?incident=${encodeURIComponent(logsView.incident)}`;
  return `<div class="panel"><div class="panel-head"><h2>사고</h2><a class="btn small right" href="${href}">zip 받기</a></div>
    <pre class="summary">${esc(detail.summary)}</pre>
    <div class="tabs files">${names.map((n) => `<button class="${n === logsView.file ? "on" : ""}" data-action="file" data-id="${esc(n)}">${esc(n)}</button>`).join("")}</div>
    ${logsView.file ? `<pre class="log">${esc(detail.files[logsView.file])}</pre>` : ""}</div>`;
}
function groupedEvents() {  // the same problem is one line with a count; the newest stands for it
  const rows = new Map();
  for (const e of logsView.events) {
    if (logsView.level === "problem" ? e.level === "info" : logsView.level && e.level !== logsView.level) continue;
    const key = `${e.dev}|${e.level}|${e.text}`;
    const old = rows.get(key);
    if (!old) rows.set(key, { ...e, data: { ...e.data, count: e.data.count || 1 } });
    else {
      old.data.count += e.data.count || 1;
      if (!old.data.incident && e.data.incident) old.data.incident = e.data.incident;
    }
  }
  return [...rows.values()].slice(0, 200);
}
function renderLogs() {
  loadLogs(false);
  renderPanes();
  const v = logsView;
  const options = (items, chosen, all) => (all ? `<option value="">${all}</option>` : "") +
    items.map(([value, label]) => `<option value="${esc(value)}" ${value === chosen ? "selected" : ""}>${esc(label)}</option>`).join("");
  setHTML($("record-head"), `<h2>문제 기록</h2>
      <select id="logs-sid" aria-label="세션">${v.sessions.map((s) => `<option value="${s.id}" ${s.id === v.sid ? "selected" : ""}>${s.id === S.session ? "지금 세션" : s.id}${s.incidents ? ` · 사고 ${s.incidents}` : ""}</option>`).join("")}</select>
      <select id="logs-dev" aria-label="장치">${options(Object.values(D.devices).map((d) => [d.id, d.title]), v.dev, "모든 장비")}</select>
      <select id="logs-level" aria-label="수준">${options([["problem", "문제와 주의"], ["bad", "문제만"], ["", "모든 기록"]], v.level)}</select>
      <span class="right chips">${v.sid ? `<a class="btn small" href="/api/sessions/${v.sid}/export">세션 zip</a>` : ""}
      <button class="btn small" data-action="new-session">새 세션</button></span>`);
  setHTML($("record-body"), `<ul class="problems">${groupedEvents().map(problemRow).join("") || '<li class="muted">문제가 없습니다</li>'}</ul>`);
  setHTML($("record-incident"), v.incident ? incidentView() : "");
}

// ---------- log panes ----------
// Several logs side by side. A pane follows a device (whichever of its processes runs) or one process.
const panesView = (() => {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("hub.panes") || "{}"); } catch { /* start fresh */ }
  return { n: [1, 2, 4].includes(saved.n) ? saved.n : 2, src: Array.isArray(saved.src) ? saved.src : [], only: Boolean(saved.only) };
})();
const panes = [0, 1, 2, 3].map(() => ({ src: "", pid: null, run: null, chosen: "", offset: 0, rest: "", filter: null, sig: "", busy: false, gen: 0 }));
const MAX_LINES = 3000;
function savePanes() {
  try { localStorage.setItem("hub.panes", JSON.stringify(panesView)); } catch { /* storage blocked */ }
}
function recorderPid() {
  const check = Object.values(D.checks).find((c) => c.link && c.kind === "http" && c.page === "rec");
  const own = Object.values(D.processes).filter((p) => check && p.ready_check === check.id).map((p) => p.id);
  return own.find((pid) => ALIVE.includes(stateOf(pid).state)) || own[0] || null;
}
function paneSource(k) {
  const valid = (src) => src && (src.startsWith("d:") ? D.devices[src.slice(2)] : D.processes[src.slice(2)] || S.processes[src.slice(2)]);
  if (valid(panesView.src[k])) return panesView.src[k];
  const rec = recorderPid();
  const defaults = [...["arm", "leap"].filter((d) => D.devices[d]).map((d) => `d:${d}`), ...(rec ? [`p:${rec}`] : []),
    ...Object.keys(D.devices).filter((d) => !["arm", "leap"].includes(d)).map((d) => `d:${d}`),
    ...Object.keys(D.processes).map((p) => `p:${p}`)];
  return defaults[k] || defaults[0] || "";
}
async function resolvePane(src) {  // -> {pid, run, filter}
  if (src.startsWith("p:")) return { pid: src.slice(2), run: "", filter: null };
  const d = D.devices[src.slice(2)];
  const own = [...d.processes, ...d.tools];
  const live = own.filter((pid) => stateOf(pid).state !== "off")
    .sort((a, b) => ALIVE.includes(stateOf(b).state) - ALIVE.includes(stateOf(a).state) || (stateOf(b).started_at || 0) - (stateOf(a).started_at || 0));
  if (live.length && ALIVE.includes(stateOf(live[0]).state)) return { pid: live[0], run: "", filter: null };
  const rec = recorderPid();
  const viaRecorder = d.recorder_stream.length && rec ? { pid: rec, run: "", filter: d.recorder_stream } : null;
  if (viaRecorder && ALIVE.includes(stateOf(rec).state)) return viaRecorder;
  if (live.length) return { pid: live[0], run: "", filter: null };
  const past = await Promise.all(own.map(async (pid) => ({ pid, run: (await api(`/api/process/${pid}/runs`)).runs[0] || "" })));
  const newest = past.filter((p) => p.run).sort((a, b) => (a.run < b.run ? 1 : -1))[0];
  return newest ? { ...newest, filter: null } : viaRecorder || { pid: own[0] || null, run: "", filter: null };
}
function renderPanes() {
  setHTML($("logs-head"), `<h1>로그</h1><span class="chips">${[1, 2, 4].map((n) => `<button class="chip ${panesView.n === n ? "on" : ""}" data-action="layout" data-id="${n}">창 ${n}개</button>`).join("")}</span>
    <span class="chips right"><button class="chip ${panesView.only ? "" : "on"}" data-action="only" data-id="">모든 줄</button><button class="chip ${panesView.only ? "on" : ""}" data-action="only" data-id="1">문제만</button></span>`);
  const root = $("logs-panes");
  root.className = `panes n${panesView.n} ${panesView.only ? "only-bad" : ""}`;
  setHTML(root, Array.from({ length: panesView.n }, (_, k) => `<section class="pan"><header><span id="pane-src-${k}"></span><span class="muted name" id="pane-name-${k}"></span>
    <span class="right" id="pane-runs-${k}"></span></header><pre class="log" id="pane-log-${k}" tabindex="0" data-empty="아직 출력이 없습니다"></pre></section>`).join(""));
  for (let k = 0; k < panesView.n; k += 1) {
    const src = paneSource(k);
    const option = (value, label) => `<option value="${esc(value)}" ${value === src ? "selected" : ""}>${esc(label)}</option>`;
    setHTML($(`pane-src-${k}`), `<select data-pane="${k}" aria-label="로그 창 ${k + 1}"><optgroup label="장비">${Object.values(D.devices).map((d) => option(`d:${d.id}`, d.title)).join("")}</optgroup>
      ${D.groups.map((g) => `<optgroup label="${esc(g)}">${Object.values(D.processes).filter((p) => p.group === g).map((p) => option(`p:${p.id}`, p.title)).join("")}</optgroup>`).join("")}
      ${D.processes[src.slice(2)] || src.startsWith("d:") ? "" : option(src, src.slice(2))}</select>`);
  }
}
function paneLine(pane, line) {
  if (pane.filter && !pane.filter.some((name) => new RegExp(`\\b${name}\\b`).test(line))) return null;
  const el = document.createElement("div");
  const stream = /\[tactile-rec\] stream \w+: (\w+)/.exec(line);
  el.className = line.startsWith("$ ") ? "cmd" : stream ? (["error", "stale"].includes(stream[1]) ? "err" : stream[1] === "ok" ? "" : "wrn") : ERROR_LINE.test(line) ? "err" : "";
  el.textContent = line || " ";
  return el;
}
async function pollPane(k) {
  const pane = panes[k];
  const pre = $(`pane-log-${k}`);
  if (!pre || pane.busy) return;
  pane.busy = true;
  try {
    const src = paneSource(k);
    const sig = src + "|" + (src.startsWith("d:") ? [...D.devices[src.slice(2)].processes, ...D.devices[src.slice(2)].tools, recorderPid()] : [src.slice(2)])
      .map((pid) => (pid ? `${pid}:${stateOf(pid).state}:${stateOf(pid).run || ""}` : "")).join(",");
    if (sig !== pane.sig || pre !== pane.pre) {
      if (src !== pane.src) pane.chosen = pane.wanted || "";
      pane.wanted = "";
      const to = await resolvePane(src);
      if (to.pid !== pane.pid || src !== pane.src || pre !== pane.pre) { pane.run = null; if (to.pid !== pane.pid && src === pane.src) pane.chosen = ""; }
      Object.assign(pane, { src, sig, pre, pid: to.pid, past: to.run, filter: to.filter });
      if (pane.pid) {
        const { runs } = await api(`/api/process/${pane.pid}/runs`);
        setHTML($(`pane-runs-${k}`), runs.length > 1 ? `<select data-pane-run="${k}" aria-label="볼 실행"><option value="">최근 실행</option>${runs.map((run) =>
          `<option value="${esc(run)}" ${run === pane.chosen ? "selected" : ""}>${esc(runLabel(run))}</option>`).join("")}</select>` : "");
      }
      $(`pane-name-${k}`).textContent = src.startsWith("d:") && pane.pid ? titleOf(pane.pid) + (pane.filter ? " 에서" : "") : "";
    }
    if (!pane.pid) { pre.textContent = ""; return; }
    for (let round = 0; round < 8; round += 1) {
      const gen = pane.gen;
      const run = pane.chosen || pane.past;
      const asked = pane.run === null ? 0 : pane.offset;
      const res = await api(`/api/process/${pane.pid}/log?offset=${asked}${run ? `&run=${encodeURIComponent(run)}` : ""}`);
      if (gen !== pane.gen || pre !== $(`pane-log-${k}`)) return;  // changed while we waited
      if (res.run !== pane.run) {
        pane.rest = "";
        pre.textContent = "";
        const restart = pane.run !== null && asked !== 0;
        pane.run = res.run;
        pane.offset = 0;
        if (restart) continue;
      }
      if (res.offset === pane.offset) break;
      pane.offset = res.offset;
      const atEnd = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;  // scrolled up: stay there
      const lines = (pane.rest + res.text).split("\n");
      pane.rest = lines.pop();
      const fragment = document.createDocumentFragment();
      for (const line of lines.slice(-MAX_LINES)) { const el = paneLine(pane, line); if (el) fragment.appendChild(el); }
      const tail = pre.querySelector(".tail");
      if (tail) tail.remove();
      pre.appendChild(fragment);
      if (pane.rest) { const el = paneLine(pane, pane.rest); if (el) { el.classList.add("tail"); pre.appendChild(el); } }  // a prompt without a newline
      while (pre.childNodes.length > MAX_LINES) pre.removeChild(pre.firstChild);
      if (atEnd) pre.scrollTop = pre.scrollHeight;
    }
  } catch { /* the state poll reports a lost connection */ } finally { pane.busy = false; }
}
function pollPanes() {
  if (page !== "logs" || !D || !S) return;
  for (let k = 0; k < panesView.n; k += 1) pollPane(k);
}
function resetPane(k, chosen) {
  Object.assign(panes[k], { sig: "", run: null, offset: 0, rest: "", chosen: chosen || "", wanted: chosen || "", gen: panes[k].gen + 1 });
}
function showLog(src, run) {  // in the first pane
  panesView.src = [0, 1, 2, 3].map((k) => (k ? paneSource(k) : src));
  savePanes();
  resetPane(0, run);
  setPage("logs");
  pollPanes();
}
function openIncident(id) {
  Object.assign(logsView, { incident: id, file: null, sid: page === "logs" ? logsView.sid : S.session });
  setPage("logs");
  loadLogs(true).then(() => $("record-incident").scrollIntoView({ block: "nearest" }));
}

// ---------- log ----------
function appendLog(text) {
  const pre = $("log");
  if (!pre || !text) return;
  const fragment = document.createDocumentFragment();
  const lines = text.split("\n");
  lines.forEach((line, i) => {
    const piece = i < lines.length - 1 ? line + "\n" : line;
    if (!piece) return;
    const cls = line.startsWith("$ ") ? "cmd" : ERROR_LINE.test(line) ? "err" : "";
    if (cls) {
      const span = document.createElement("span");
      span.className = cls;
      span.textContent = piece;
      fragment.appendChild(span);
    } else {
      fragment.appendChild(document.createTextNode(piece));
    }
  });
  pre.appendChild(fragment);
  while (pre.childNodes.length > 5000) pre.removeChild(pre.firstChild);
  if ($("follow").checked) pre.scrollTop = pre.scrollHeight;
}
async function pollLog() {
  if (!selected || log.busy || !$("log")) return;
  log.busy = true;
  const pid = selected;
  try {
    const asked = log.offset;
    const query = `offset=${asked}` + (log.chosen ? `&run=${encodeURIComponent(log.chosen)}` : "");
    const res = await api(`/api/process/${pid}/log?${query}`);
    if (pid !== selected) return;
    if (res.run !== log.run) {       // a new run started (or first load): begin from its top
      log.run = res.run;
      $("log").textContent = "";
      if (asked !== 0) { log.offset = 0; log.busy = false; return pollLog(); }
    }
    log.offset = res.offset;
    appendLog(res.text);
    const current = stateOf(pid).run || "";
    if (log.runsFor !== pid + current) {
      log.runsFor = pid + current;
      const { runs } = await api(`/api/process/${pid}/runs`);
      $("run-select").innerHTML = '<option value="">현재 / 가장 최근 실행</option>' +
        runs.map((run) => `<option value="${esc(run)}" ${run === log.chosen ? "selected" : ""}>${esc(runLabel(run))}</option>`).join("");
    }
  } catch { /* the state poll reports a lost connection */ } finally { log.busy = false; }
}

// ---------- recorder page ----------
// The recorder is its own program on its own port (the check that has a `link`). Its page is
// shown here in a frame, so recording does not need a second browser tab. The frame is loaded
// once per start of the recorder: the 1 s redraw must not reload it.
function recorderUrl(target) {
  const url = new URL(target);
  // The config names the recorder as seen from the hub PC. A tablet must ask the hub PC too.
  if (["127.0.0.1", "localhost"].includes(url.hostname)) url.hostname = location.hostname;
  return url.href;
}
const PEDAL_STATUS_LABEL = {
  connected: "연결됨", disconnected: "미연결", permission_denied: "권한 필요",
  disabled: "꺼짐", error: "오류",
};
const PEDAL_TONES = {
  return: [[523, 0.08], [659, 0.08], [784, 0.14]],
  zero: [[740, 0.09], [880, 0.11]],
  arm: [[620, 0.07], [620, 0.07]],
  warn: [[392, 0.14], [330, 0.14]],
  error: [[220, 0.16], [196, 0.2]],
  hint: [[480, 0.07]],
};
let pedalOpen = false;
let lastPedalSeq = null;
let pedalAudio = null;
function pedalBeep(tone) {
  const seq = PEDAL_TONES[tone];
  if (!seq) return;
  try {
    pedalAudio = pedalAudio || new (window.AudioContext || window.webkitAudioContext)();
    let at = pedalAudio.currentTime;
    for (const [hz, seconds] of seq) {
      const osc = pedalAudio.createOscillator(), gain = pedalAudio.createGain();
      osc.frequency.value = hz;
      gain.gain.setValueAtTime(0.11, at);
      gain.gain.exponentialRampToValueAtTime(0.001, at + seconds);
      osc.connect(gain).connect(pedalAudio.destination);
      osc.start(at); osc.stop(at + seconds);
      at += seconds + 0.04;
    }
  } catch { /* no audio device */ }
}
function handlePedalEvent(ev, announce) {
  if (!ev || typeof ev.seq !== "number") return;
  if (lastPedalSeq === null) { lastPedalSeq = ev.seq; return; }  // ignore old event on first page load
  if (ev.seq <= lastPedalSeq) return;
  lastPedalSeq = ev.seq;
  if (!announce) return;
  if (ev.tone) pedalBeep(ev.tone);
  if (ev.message) toast(`풋 페달 · ${ev.message}`, !ev.ok && ev.tone === "error");
}
function connectPedalSocket() {
  try {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws/pedal`);
    ws.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "pedal_state" && msg.pedal && msg.pedal.last_event) {
          handlePedalEvent(msg.pedal.last_event, false);
        } else if (msg.type === "pedal_event" && msg.event) {
          handlePedalEvent(msg.event, true);
          tick();
        }
      } catch { /* ignore */ }
    };
    ws.onclose = () => { setTimeout(connectPedalSocket, 2500); };
  } catch { /* polling in tick() still receives pedal events */ }
}

function renderPedalChip() {
  const p = S && S.pedal;
  if (!p || !p.enabled) return "";
  const dotCls = p.paused ? "starting" : p.status === "connected" ? "ok"
    : ["permission_denied", "error"].includes(p.status) ? "bad" : "";
  const stateTxt = p.paused ? "잠금" : (PEDAL_STATUS_LABEL[p.status] || p.status);
  const modeTxt = p.save_and_return ? " · 원스톱" : "";
  return `<li><button type="button" class="btn small pedal-toggle" data-action="pedal-toggle">
    <span class="dot ${dotCls}"></span>풋 페달 <b>${esc(stateTxt)}</b>${esc(modeTxt)}</button></li>`;
}
function renderPedalBar() {
  const box = $("pedal-bar");
  const p = S && S.pedal;
  if (!p || !p.enabled || (!pedalOpen && p.status !== "permission_denied")) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const held = new Set(p.held || []);
  const t = p.timings || {};
  const retLabel = (D && D.processes && D.processes.arm_return_pose3)
    ? shortOf("arm_return_pose3") : "팔 시작 자세 복귀";
  const midShort = p.save_and_return ? `성공 저장 + ${retLabel}` : "성공 저장";
  const midLong = p.middle_long_action === "save_failure" ? "실패 저장" : "버리기 (녹화 중 중단·버리기)";
  const rightAct = p.return_confirm === "double_tap"
    ? `2회(${t.double_tap_window_s || 3}초 내) = ${retLabel}`
    : `길게 ${t.return_press_s || 1}초 = ${retLabel}`;
  const last = p.last_event ? `최근 동작: ${p.last_event.message}` : "최근 동작 없음";
  const raw = p.last_raw_key ? `마지막 키: ${p.last_raw_key.name} (code=${p.last_raw_key.code})` : "";
  setHTML(box, `
    <div class="pedal-head">
      <strong>3구 풋 페달</strong>
      <span class="muted">${esc(p.detail || "")}</span>
      <div class="right">
        <label><input type="checkbox" id="pedal-one-stop" ${p.save_and_return ? "checked" : ""}> 성공 저장 후 바로 팔 복귀</label>
        <button type="button" class="btn small ${p.paused ? "primary" : ""}" data-action="pedal-pause">${p.paused ? "잠금 해제" : "일시 잠금"}</button>
        <button type="button" class="btn small" data-action="pedal-toggle">접기</button>
      </div>
    </div>
    ${p.fix ? `<div class="pedal-fix">권한 설정 필요: ${esc(p.fix)}</div>` : ""}
    <div class="pedal-grid">
      <div class="pedal-slot ${held.has("left") ? "held" : ""}">
        <div class="slot-top">좌 <kbd>${esc(p.keys?.left || "A")}</kbd></div>
        <div class="slot-desc">대기 = 녹화 시작 · 녹화 중 = 정지</div>
      </div>
      <div class="pedal-slot ${held.has("middle") ? "held" : ""}">
        <div class="slot-top">중 <kbd>${esc(p.keys?.middle || "B")}</kbd></div>
        <div class="slot-desc">검토 짧게 = ${esc(midShort)} · 길게(${t.long_press_s || 0.9}초) = ${esc(midLong)} · 대기 길게(${t.zero_press_s || 1.2}초) = 촉각 영점</div>
      </div>
      <div class="pedal-slot ${held.has("right") ? "held" : ""}">
        <div class="slot-top">우 <kbd>${esc(p.keys?.right || "C")}</kbd></div>
        <div class="slot-desc">${esc(rightAct)} (녹화 중 차단)</div>
      </div>
    </div>
    <div class="pedal-meta"><span>${esc(last)}</span>${raw ? `<span>${esc(raw)}</span>` : ""}</div>`);
}

function renderStrip(name, link) {  // what this page needs, each with its own button
  const pids = name === "rec" ? Object.values(D.processes).filter((p) => p.page === name).map((p) => p.id) : [];
  const devs = name === "rec" ? ["arm", "leap"].filter((id) => D.devices[id]) : [];
  const pedalChip = name === "rec" ? renderPedalChip() : "";
  $(`${name}-strip`).hidden = !pids.length && !link && !pedalChip;
  setHTML($(`${name}-strip`), devs.map((id) => {
    const d = D.devices[id];
    const live = d.processes.filter((pid) => ALIVE.includes(stateOf(pid).state) && !/^rosbag/.test(pid));
    const st = live.length ? stateOf(live[0]) : null;
    return `<li><span class="dot ${devState(id).level === "bad" && live.length ? "bad" : st ? st.state : ""}"></span>${esc(d.title)} <b>${st ? LABEL[st.state] : "꺼짐"}</b>${live.length ? optionTags(live[0]) : ""}</li>`;
  }).join("") + pedalChip + pids.map((pid) => {
    const st = stateOf(pid);
    const [subClass, sub] = rowSub(pid, D.processes[pid], st);
    const noisy = st.state !== "off" && ["warn", "bad"].includes(subClass);
    return `<li>${st.state === "off" ? "" : `<span class="dot ${st.remote_left ? "failed" : st.state}"></span>${esc(titleOf(pid))}
      <span class="tag ${st.state}">${LABEL[st.state]}</span>${rowButton(pid, D.processes[pid], st)}`}
      ${pid === "arm_return_pose3" && st.state === "ready" ? '<span class="sub warn">leader 를 잡고 약 2° 움직이면 텔레옵이 다시 시작됩니다</span>' : ""}
      ${noisy ? `<span class="sub ${subClass}">${esc(sub)}</span>` : ""}</li>`;
  }).join("") + (link ? `<li class="right"><a href="${esc(link)}" target="_blank" rel="noopener">새 창으로 열기</a></li>` : ""));
  if (name === "rec") renderPedalBar();
}
function renderFramePage(name) {
  const check = Object.values(D.checks).find((c) => c.link && c.kind === "http" && (c.page || "rec") === name);
  const up = Boolean(check && (S.checks[check.id] || {}).ok);
  const frame = $(`${name}-frame`);
  renderStrip(name, up ? recorderUrl(check.target) : "");
  if (name === "policy") {
    const top = $("policy-top");
    if (up !== top._up) { top.open = !up; top._up = up; }  // folds once the runner's own page is there
    setHTML($("policy-chips"), deviceChips());
    renderMain($("policy-body"), mainProfile("policy"));
  }
  if (up && frame.hidden) {
    const url = new URL(recorderUrl(check.target));
    url.searchParams.set("_t", String(Date.now()));
    frame.src = url.href;
  }
  if (!up && !frame.hidden) frame.removeAttribute("src");
  frame.hidden = !up;
  $(`${name}-off`).hidden = up;
  if (up) return;
  if (name === "policy") { setHTML($("policy-off"), ""); return; }
  const starters = Object.values(D.processes).filter((p) => p.ready_check === (check || {}).id && !p.trial);
  setHTML($("rec-off"), `<div class="panel"><h2>녹화기가 꺼져 있습니다</h2>
    ${check ? "" : '<p class="muted">hub.yaml 의 checks 에 link 가 있는 http 점검이 없습니다.</p>'}
    <div class="actions">${starters.map((p) => { const st = stateOf(p.id); return `${rowButton(p.id, p, st)}<span class="muted">${esc(st.state === "off" ? st.blockers.join(" / ") : rowSub(p.id, p, st)[1])}</span>`; }).join(" ")}
    <button class="btn small" data-page-go="run">수집 화면으로</button></div></div>`);
}

// ---------- camera alignment page ----------
const ALIGN_DEFAULTS = { show_guide: true, show_detected: true, show_edges: false, ghost_alpha: 0.0, fill_alpha: 0.08 };
const alignView = {
  mode: null,            // "opencv" | "rec" | "policy" | "off"
  status: null,          // last /api/cam_align/status response
  busy: false,
  synced: false,
  cfg: { ...ALIGN_DEFAULTS },
};
let alignPushTimer = null;

function alignModeNow() {
  const alignUp = Boolean((S.checks.cam_align_ui || {}).ok);
  if (alignUp) return "opencv";
  const recCheck = Object.values(D.checks).find((c) => c.link && c.kind === "http" && (c.page || "rec") === "rec");
  if (recCheck && (S.checks[recCheck.id] || {}).ok) return "rec";
  const polCheck = Object.values(D.checks).find((c) => c.link && c.kind === "http" && c.page === "policy");
  if (polCheck && (S.checks[polCheck.id] || {}).ok) return "policy";
  return "off";
}

function syncAlignControls() {
  const c = alignView.cfg;
  const opencv = alignView.mode === "opencv";
  $("align-opt-guide").checked = Boolean(c.show_guide);
  $("align-opt-detected").checked = Boolean(c.show_detected);
  $("align-opt-edges").checked = Boolean(c.show_edges);
  $("align-opt-ghost").value = String(Math.round(c.ghost_alpha * 100));
  $("align-ghost-val").textContent = `${Math.round(c.ghost_alpha * 100)}%`;
  $("align-opt-fill").value = String(Math.round(c.fill_alpha * 100));
  $("align-fill-val").textContent = `${Math.round(c.fill_alpha * 100)}%`;
  $("align-opt-detected").disabled = !opencv;
  $("align-opt-edges").disabled = !opencv;
  $("align-opt-detected-wrap").classList.toggle("disabled", !opencv);
  $("align-opt-edges-wrap").classList.toggle("disabled", !opencv);

  // Client-side SVG + ghost styling for fallback / off preview modes
  const svg = $("align-svg");
  const ghost = $("align-ghost");
  const fill = $("align-svg-fill");
  if (fill) fill.setAttribute("fill-opacity", String(c.fill_alpha));
  if (opencv) {
    svg.hidden = true;
    ghost.hidden = true;
  } else {
    svg.hidden = !c.show_guide;
    const showGhost = alignView.mode !== "off" && c.ghost_alpha > 0.005;
    ghost.hidden = !showGhost;
    if (showGhost) ghost.style.opacity = String(c.ghost_alpha);
  }
}

function pushAlignConfig(immediate) {
  syncAlignControls();
  if (alignView.mode !== "opencv") return;
  const send = () => {
    api("/api/cam_align/config", alignView.cfg).catch(() => { /* reflected on next status poll */ });
  };
  clearTimeout(alignPushTimer);
  if (immediate) send();
  else alignPushTimer = setTimeout(send, 80);
}

function stopAlignStream() {
  const img = $("align-img");
  if (img && img.hasAttribute("src")) img.removeAttribute("src");
  alignView.mode = null;
}

function renderAlignMetrics(mode) {
  const el = $("align-metrics");
  const fpsEl = $("align-fps");
  const st = alignView.status;
  if (mode === "opencv") {
    if (!st || !st.running) {
      fpsEl.textContent = "";
      setHTML(el, '<p class="muted">카메라 정렬 서버 응답을 기다리는 중…</p>');
      return;
    }
    fpsEl.textContent = st.fps ? `${st.fps} fps` : "";
    if (st.error) {
      setHTML(el, `<div class="notice bad">${esc(st.error)}</div>`);
      return;
    }
    const a = st.alignment;
    if (!a) {
      setHTML(el, '<p class="muted">첫 카메라 프레임을 기다리는 중…</p>');
      return;
    }
    const badge = { ok: "정렬 완료", warn: "미세 조정 필요", bad: "크게 어긋남", unknown: "경계 미검출" }[a.status] || a.status;
    const fmt = (v, unit) => (v === null || v === undefined ? "-" : `${v > 0 ? "+" : ""}${v}${unit}`);
    const edgeNames = [["seam", "매트 경계"], ["right", "우측 경계"], ["left", "좌측 경계"], ["top", "상단 프로파일"]];
    const pills = edgeNames.map(([k, label]) => {
      const e = (a.edges || {})[k];
      const ok = Boolean(e && e.ok);
      const off = ok ? Math.abs(e.offset_px) : null;
      const dot = !ok ? "wait" : off <= 5 ? "ok" : off <= 14 ? "warn" : "bad";
      return `<span class="align-edge-pill"><span class="dot ${dot}"></span>${esc(label)}${ok ? ` <code>${e.offset_px > 0 ? "+" : ""}${e.offset_px}px</code>` : " 미검출"}</span>`;
    }).join("");
    setHTML(el, `<div class="align-banner ${esc(a.status)}"><span class="dot ${a.status === "unknown" ? "wait" : esc(a.status)}"></span><b>${esc(badge)}</b>
        <span class="align-score">${esc(a.score)}%</span></div>
      <ul class="align-guide">${(a.guidance || []).map((g) => `<li>${esc(g)}</li>`).join("")}</ul>
      <div class="align-grid">
        <div class="align-kv"><span>좌우 오차 (dx)</span><b>${esc(fmt(a.dx_px, " px"))}</b></div>
        <div class="align-kv"><span>상하 오차 (dy)</span><b>${esc(fmt(a.dy_px, " px"))}</b></div>
        <div class="align-kv"><span>수평 기울기 (Roll)</span><b>${esc(fmt(a.roll_deg, "°"))}</b></div>
        <div class="align-kv"><span>거리·폭 차이</span><b>${esc(fmt(a.width_px, " px"))}</b></div>
      </div>
      <div class="align-edges">${pills}</div>`);
    return;
  }
  fpsEl.textContent = "";
  if (mode === "rec" || mode === "policy") {
    const owner = mode === "rec" ? "녹화기" : "모델 실행기";
    setHTML(el, `<div class="align-banner"><span class="dot ok"></span><b>${esc(owner)} 스트림 가이드 모드</b></div>
      <p class="help">${esc(owner)} 가 D435i 를 사용 중이라 실시간 영상 위에 기준 사다리꼴 가이드를 겹쳐 보여 줍니다.\n\nOpenCV 자동 수치 측정(좌우·상하·기울기·거리)을 쓰려면 ${esc(owner)} 를 끈 뒤 위쪽의 "D435i 정렬 켜기" 를 누르세요.</p>`);
    return;
  }
  const proc = D.processes.cam_align;
  const stProc = stateOf("cam_align");
  const sub = proc ? rowSub("cam_align", proc, stProc)[1] : "hub.yaml 에 cam_align 프로세스가 없습니다";
  setHTML(el, `<div class="align-banner"><span class="dot ${stProc.state === "starting" ? "starting" : "idle"}"></span><b>${stProc.state === "starting" ? "카메라 여는 중" : "대기 중"}</b></div>
    <p class="help">오른쪽 위 "D435i 정렬 켜기" 를 누르면 OpenCV 로 실시간 사다리꼴 가이드와 정렬 오차(좌우·상하·기울기·거리)를 표시합니다.</p>
    ${sub ? `<div class="notice ${stProc.state === "failed" ? "bad" : "warn"}">${esc(sub)}</div>` : ""}`);
}

function renderCamAlign() {
  const mode = alignModeNow();
  const proc = D.processes.cam_align;
  const st = stateOf("cam_align");
  const modeTag = {
    opencv: '<span class="tag ok">OpenCV 실시간 측정</span>',
    rec: '<span class="tag">녹화기 스트림 가이드</span>',
    policy: '<span class="tag">모델 실행기 스트림 가이드</span>',
    off: '<span class="tag">꺼짐</span>',
  }[mode];
  let actionBtn = "";
  if (proc) {
    if (ALIVE.includes(st.state)) {
      actionBtn = st.state === "stopping"
        ? (st.stop_overdue ? '<button class="btn small stop" data-action="kill" data-id="cam_align">강제 종료</button>' : '<button class="btn small" disabled>끄는 중</button>')
        : '<button class="btn small danger" data-action="stop" data-id="cam_align">정렬 끄기</button>';
    } else {
      const blocked = st.blockers && st.blockers.length;
      actionBtn = `<button class="btn small primary" data-action="start" data-id="cam_align" ${blocked ? "disabled" : ""}>D435i 정렬 켜기</button>`;
    }
  }
  setHTML($("align-head"), `<h1>카메라 정렬 (D435i)</h1>${modeTag}
    <span class="right chips">${actionBtn}${proc ? '<button class="btn small" data-action="log" data-id="cam_align">로그</button>' : ""}</span>`);

  const img = $("align-img");
  const empty = $("align-empty");
  if (mode !== alignView.mode) {
    alignView.mode = mode;
    alignView.synced = false;
    if (mode === "opencv") {
      img.hidden = false;
      img.src = `/api/cam_align/stream?_t=${Date.now()}`;
      empty.hidden = true;
      pushAlignConfig(true);
    } else if (mode === "rec" || mode === "policy") {
      img.hidden = false;
      img.src = `/api/cam_align/fallback-stream?source=${mode}&_t=${Date.now()}`;
      empty.hidden = true;
    } else {
      // Show reference frame behind the guide so operator sees target geometry immediately
      img.hidden = false;
      img.src = "/static/cam_align_ref.jpg";
      empty.hidden = false;
    }
  }
  if (mode === "off") {
    const blocked = st.blockers && st.blockers.length;
    setHTML(empty, `<b>기준 구도 미리보기 (2026-12-28 18:01)</b>
      <p>${st.state === "starting" ? "D435i 카메라 정렬 서버를 켜는 중입니다…"
        : blocked ? `지금 켤 수 없습니다: ${esc(st.blockers.join(" / "))}`
        : "아래 버튼을 누르면 실시간 D435i 영상에 사다리꼴 가이드와 OpenCV 정렬 오차가 표시됩니다."}</p>
      ${proc && !ALIVE.includes(st.state) ? `<div><button class="btn primary" data-action="start" data-id="cam_align" ${blocked ? "disabled" : ""}>D435i 정렬 켜기</button></div>` : ""}`);
  }

  syncAlignControls();
  renderAlignMetrics(mode);

  const cam = alignView.status && alignView.status.camera;
  const caption = mode === "opencv" && cam
    ? `<span><b>${esc(cam.model || "RealSense D435i")}</b>${cam.serial ? ` · S/N <code>${esc(cam.serial)}</code>` : ""}</span>
       <span><code>${esc(cam.width)}×${esc(cam.height)}</code></span>
       <span>노란 실선: 사다리꼴 외곽 · 초록 점선: 프로파일↔매트 경계</span>`
    : mode === "rec" || mode === "policy"
      ? `<span>소스: <b>${mode === "rec" ? "녹화기" : "모델 실행기"}</b> <code>cam_ext</code></span><span>노란 실선: 사다리꼴 외곽 · 초록 점선: 프로파일↔매트 경계</span>`
      : `<span>기준: <code>2026-12-28_1801_hamin / ep_0001</code> · <code>640×480</code></span>`;
  setHTML($("align-caption"), caption);
}

async function pollCamAlign() {
  if (page !== "cam_align" || !D || !S || alignView.busy) return;
  if (alignModeNow() !== "opencv") { alignView.status = null; return; }
  alignView.busy = true;
  try {
    const res = await api("/api/cam_align/status");
    alignView.status = res;
    if (res.running && res.config && !alignView.synced) {
      alignView.synced = true;
      pushAlignConfig(true);
    }
    renderAlignMetrics("opencv");
    renderCamAlign();
  } catch { /* connection state handled by tick() */ } finally { alignView.busy = false; }
}

// ---------- main loop ----------
function render() {
  if (!D || !S) return;
  PAGES.forEach((p) => { $(`page-${p}`).hidden = page !== p; });
  $("work").hidden = !WORK_PAGES.includes(page);
  document.querySelector(".app").classList.toggle("wide", FRAME_PAGES.includes(page));
  renderNav();
  if (page === "device") renderDevices();
  else if (page === "tools") renderTools();
  else if (page === "profile") renderProfile(D.profiles.find((p) => p.id === pageArg) || D.profiles[0]);
  else if (page === "logs") renderLogs();
  else if (page === "run") renderRun();
  else if (page === "cam_align") renderCamAlign();
  else if (FRAME_PAGES.includes(page)) renderFramePage(page);
  else if (page === "all") renderAll();
  if (page !== "cam_align" && alignView.mode !== null) stopAlignStream();
  if (WORK_PAGES.includes(page)) renderDetail();
}
let knownLoad = null;
async function tick() {
  try {
    const state = await api("/api/state");
    if (!D || knownLoad !== state.loaded_at) {
      D = await api("/api/describe");
      knownLoad = state.loaded_at;
    }
    S = state;
    if (S.pedal && S.pedal.last_event) handlePedalEvent(S.pedal.last_event, true);
    $("conn-dot").className = "dot ok";
    $("conn-text").textContent = "hub 연결됨";
    render();
  } catch (error) {
    $("conn-dot").className = "dot bad";
    $("conn-text").textContent = "hub 와 끊김 (프로세스는 tmux 에서 계속 돕니다)";
  }
}
function setPage(next, arg) {
  next = OLD_PAGES[next] || next;
  page = PAGES.includes(next) ? next : "run";
  pageArg = null;
  if (page === "device") pageArg = D && D.devices[arg] ? arg : null;
  if (page === "profile") {
    pageArg = D && D.profiles.some((p) => p.id === arg) ? arg : null;
    if (!pageArg) page = "tools";
  }
  const hash = "#" + page + (pageArg ? "/" + pageArg : "");
  if (location.hash !== hash) history.pushState(null, "", hash);
  if (page === "logs") loadLogs(true);
  if (page !== "cam_align") stopAlignStream();
  render();
  if (page === "cam_align") pollCamAlign();
}

document.addEventListener("click", (event) => {
  const go = event.target.closest("[data-page-go]");
  if (go) { setPage(go.dataset.pageGo, go.dataset.id); return; }
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const { action, id } = target.dataset;
  if (target.tagName === "A") event.preventDefault();
  if (action === "start") { event.stopPropagation(); act(() => startProcess(id)); }
  else if (action === "trial") act(() => startProcess(id, true));
  else if (action === "step") act(() => guarded(`${target.dataset.profile}:${id}`, () => startStep(D.profiles.find((p) => p.id === target.dataset.profile), Number(id))));
  else if (action === "prepare") act(() => guarded("prepare", () => prepareAll(D.profiles.find((p) => p.id === id))));
  else if (action === "more") { openRow = openRow === id ? null : id; render(); }
  else if (action === "log") showLog(`p:${id}`, target.dataset.run);
  else if (action === "devlog") showLog(`d:${id}`);
  else if (action === "layout") { panesView.n = Number(id); savePanes(); render(); pollPanes(); }
  else if (action === "only") { panesView.only = Boolean(id); savePanes(); render(); }
  else if (action === "stop") act(() => stopProcess(id));
  else if (action === "kill") act(() => killProcess(id));
  else if (action === "choose") {
    event.stopPropagation();
    try { localStorage.setItem(target.dataset.key, id); } catch { /* storage blocked */ }
    select(id);
    render();
  }
  else if (action === "remote-stop") { event.stopPropagation(); act(() => remoteStop(id, false)); }
  else if (action === "remote-kill") { event.stopPropagation(); act(() => remoteStop(id, true)); }
  else if (action === "clear") act(() => api(`/api/process/${id}/clear`, {}));
  else if (action === "select") {
    if (event.target.closest("button") && event.target.closest("button") !== target) return;
    if (!WORK_PAGES.includes(page)) setPage("all");
    select(id);
    render();
  }
  else if (action === "info") {
    event.stopPropagation();
    if (openKeys.has(id)) openKeys.delete(id); else openKeys.add(id);
    saveOpen();
    render();
  }
  else if (action === "incident") openIncident(id);
  else if (action === "jump") showLog(`p:${id}`, target.dataset.run);
  else if (action === "file") { logsView.file = id; render(); }
  else if (action === "new-session") act(async () => { await api("/api/sessions/new", {}); logsView.sid = null; await loadLogs(true); });
  else if (action === "pedal-toggle") { pedalOpen = !pedalOpen; renderPedalBar(); }
  else if (action === "pedal-pause") act(async () => {
    const next = !(S && S.pedal && S.pedal.paused);
    await api("/api/pedal/config", { paused: next });
    toast(next ? "풋 페달을 일시 잠갔습니다" : "풋 페달 잠금을 해제했습니다");
  });
});
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[data-page]");
  if (!link) return;
  event.preventDefault();
  setPage(link.dataset.page, link.dataset.arg);
});
const RETURN_STEPS = "① leader 연결을 잠시 끊고 ② 팔이 지금 자세에서 pose_4 로 움직입니다 (약 4~10초). "
  + "③ \"준비됨\"이 뜨면 leader 를 잡고 약 2° 움직여 텔레옵을 다시 시작합니다.";
let returnAsking = false;
async function triggerReturnPose3() {
  if (returnAsking || $("confirm").open) return;
  if (!D || !D.processes || !D.processes.arm_return_pose3) {
    toast("pose_4 복귀 기능(arm_return_pose3) 설정이 없습니다. '설정 다시 읽기'를 눌러 주세요.", true);
    return;
  }
  const cur = stateOf("arm_return_pose3").state;
  if (cur === "starting" || cur === "ready") {
    toast("이미 pose_4로 복귀 중입니다");
    return;
  }
  const proc = D.processes.arm_return_pose3;
  const items = proc.confirm_start.map((c) => c.text);
  if (!items.length) items.push("작업 공간과 물체 주변이 비어 있다");
  returnAsking = true;
  try {
    if (!await confirmDialog("팔을 pose_4 로 복귀 (R)", RETURN_STEPS, items, "복귀 시작")) return;
    // the hub refuses this while the recorder records
    await api("/api/process/arm_return_pose3/start", { confirmed: true });
    toast("pose_4 로 복귀합니다. 진행 상태는 화면 위에 나옵니다");
    tick();
  } catch (error) {
    toast(error.message, true);
  } finally {
    returnAsking = false;
    if (page === "rec" && !$("rec-frame").hidden) $("rec-frame").contentWindow.focus();  // keys go on working
  }
}
window.addEventListener("message", (event) => {
  if (!event.data || event.data.type !== "control_hub:return_pose3") return;
  if (page !== "rec") return;
  const frame = $("rec-frame");
  if (!frame || !frame.src) return;
  let expectedOrigin = "";
  try { expectedOrigin = new URL(frame.src).origin; } catch { return; }
  if (event.origin !== expectedOrigin) return;
  triggerReturnPose3();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.classList?.contains("row") && event.target.dataset.id) { select(event.target.dataset.id); render(); }
  else if (page === "rec" && !event.target.matches("input, select, textarea")
           && !event.ctrlKey && !event.metaKey && !event.altKey && event.code === "KeyR") {
    event.preventDefault();
    if (!event.repeat) triggerReturnPose3();
  }
});
document.addEventListener("change", (event) => {
  const el = event.target;
  if (el.dataset.choice) {
    try { localStorage.setItem(el.dataset.choice, el.value); } catch { /* storage blocked */ }
    render();
  } else if (el.dataset.pane) {
    const k = Number(el.dataset.pane);
    panesView.src = [0, 1, 2, 3].map((n) => (n === k ? el.value : paneSource(n)));
    savePanes();
    resetPane(k);
    pollPanes();
  } else if (el.dataset.paneRun) {
    const pane = panes[Number(el.dataset.paneRun)];
    Object.assign(pane, { chosen: el.value, run: null, offset: 0, rest: "", gen: pane.gen + 1 });
    pollPanes();
  } else if (el.dataset.note) {
    const done = Object.fromEntries(Object.entries(notesDone()).filter(([key]) => key.startsWith(`${S.session}:`)));
    if (el.checked) done[el.dataset.note] = true; else delete done[el.dataset.note];
    localStorage.setItem("hub.notes", JSON.stringify(done));
    render();
  } else if (el.dataset.flagGroup) {
    const pid = el.dataset.pid;
    const others = D.processes[pid].flags.filter((f) => f.group === el.dataset.flagGroup).map((f) => f.id);
    // A different output mode needs a fresh, explicit permission choice.
    if (policyPermissions(pid, [el.value])) others.push(...OUTPUT_FLAGS);
    flagChoice[pid] = [...chosenFlags(pid).filter((id) => !others.includes(id)), el.value];
    render();
  } else if (el.dataset.flag) {
    const pid = el.dataset.pid;
    const set = new Set(chosenFlags(pid));
    if (el.checked) set.add(el.dataset.flag); else set.delete(el.dataset.flag);
    flagChoice[pid] = [...set];
    render();
  } else if (["logs-sid", "logs-dev", "logs-level"].includes(el.id)) {
    logsView[el.id.slice(5)] = el.value;
    if (el.id === "logs-sid") Object.assign(logsView, { incident: null, detail: null });
    loadLogs(true);
  } else if (el.id === "run-select") {
    log.chosen = el.value; log.run = null; log.offset = 0;
    $("log").textContent = "";
    pollLog();
  } else if (el.id === "pedal-one-stop") {
    act(async () => {
      await api("/api/pedal/config", { save_and_return: el.checked });
      toast(el.checked ? "풋 페달 원스톱 모드 (성공 저장 + 팔 복귀)" : "풋 페달 역할 분리 모드");
    });
  }
});
document.addEventListener("toggle", (event) => {
  const key = event.target.dataset && event.target.dataset.key;
  if (!key) return;
  if (event.target.open) openKeys.add(key); else openKeys.delete(key);
  try { localStorage.setItem("hub.open", JSON.stringify([...openKeys])); } catch { /* storage blocked */ }
}, true);
document.addEventListener("submit", (event) => {
  if (event.target.id !== "input-form") return;
  event.preventDefault();
  const field = $("input-text");
  const text = field.value;
  field.value = "";
  act(() => api(`/api/process/${selected}/input`, { text }));
});
document.querySelectorAll(".stop-all").forEach((b) => b.addEventListener("click", () => act(stopAll)));
$("reload-btn").addEventListener("click", async () => {
  try { await api("/api/reload", {}); toast("설정을 다시 읽었습니다"); } catch (error) { toast("설정 오류: 이전 설정을 유지합니다\n" + error.message, true); }
  tick();
});

// Side menu collapse: the brand toggles it; the choice is remembered per browser.
const setSideCollapsed = (collapsed) => {
  document.querySelector(".app").classList.toggle("collapsed", collapsed);
  $("side-toggle").setAttribute("aria-expanded", String(!collapsed));
};
try { setSideCollapsed(localStorage.getItem("hub.sideCollapsed") === "1"); } catch { /* storage blocked */ }
$("side-toggle").addEventListener("click", () => {
  const collapsed = !document.querySelector(".app").classList.contains("collapsed");
  setSideCollapsed(collapsed);
  try { localStorage.setItem("hub.sideCollapsed", collapsed ? "1" : "0"); } catch { /* storage blocked */ }
});

// Camera alignment overlay controls
["align-opt-guide", "align-opt-detected", "align-opt-edges"].forEach((id) => {
  const el = $(id);
  if (!el) return;
  el.addEventListener("change", () => {
    alignView.cfg.show_guide = $("align-opt-guide").checked;
    alignView.cfg.show_detected = $("align-opt-detected").checked;
    alignView.cfg.show_edges = $("align-opt-edges").checked;
    pushAlignConfig(true);
  });
});
["align-opt-ghost", "align-opt-fill"].forEach((id) => {
  const el = $(id);
  if (!el) return;
  el.addEventListener("input", () => {
    alignView.cfg.ghost_alpha = Number($("align-opt-ghost").value) / 100;
    alignView.cfg.fill_alpha = Number($("align-opt-fill").value) / 100;
    pushAlignConfig(false);
  });
});
if ($("align-reset")) {
  $("align-reset").addEventListener("click", () => {
    alignView.cfg = { ...ALIGN_DEFAULTS };
    pushAlignConfig(true);
  });
}

const routeFromHash = () => { const [name, arg] = location.hash.slice(1).split("/"); setPage(name || "run", arg); };
window.addEventListener("hashchange", routeFromHash);
tick().then(routeFromHash);
connectPedalSocket();
setInterval(tick, 1000);
setInterval(pollLog, 1000);
setInterval(pollPanes, 1000);
setInterval(pollCamAlign, 500);

// Keep the operator page visible when presenting on another display.
if ($("demo-link")) {
  $("demo-link").onclick = (event) => {
    event.preventDefault();
    const check = Object.values(D?.checks || {}).find(c => c.link && c.kind === "http" && (c.page || "rec") === "rec");
    if (!check || !S?.checks?.[check.id]?.ok) {
      window.alert("녹화기를 먼저 켜 주세요. 녹화를 시작할 필요는 없습니다.");
      return;
    }
    const url = new URL("/static/demo.html", recorderUrl(check.target));
    const popup = window.open(url, "tactileDemo", "popup,width=" + screen.availWidth + ",height=" + screen.availHeight);
    if (popup) popup.focus();
    else window.alert("이 사이트의 팝업을 허용해 주세요.");
  };
}
