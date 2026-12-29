// Prompt, camera, joint and episode panels. app.js calls renderPanels() with every state.
const RAD = 180 / Math.PI;
const PLOT_H = 74;
const MIN_SPAN_DEG = 6;
const joints = { rows: [], last: 0, plan: null, names: [], dt: 0, window: 10, hover: null, busy: false };
let promptDirty = false;

function notice(text, bad) {
  $("notice").textContent = text;
  $("notice").className = bad ? "bad" : "muted";
}

async function send(path, body) {
  const reply = await fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(typeof data.detail === "string" ? data.detail : `HTTP ${reply.status}`);
  return data;
}

// ---------- prompt ----------
function renderPrompt(s) {
  const input = $("prompt_text");
  if (!promptDirty && document.activeElement !== input) input.value = s.prompt;
  const ready = s.state === "READY";
  input.disabled = !ready;
  $("prompt_save").disabled = !ready || !promptDirty;
}
$("prompt_text").oninput = () => { promptDirty = true; $("prompt_save").disabled = false; };
$("prompt_form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    const state = await send("api/prompt", { text: $("prompt_text").value });
    promptDirty = false;
    notice("프롬프트를 바꿨습니다. 다음 시작부터 적용됩니다.");
    render(state);
  } catch (error) { notice(`프롬프트를 바꾸지 못했습니다: ${error.message}`, true); }
};

// ---------- cameras ----------
function cameraView(name, kind, label) {
  const figure = document.createElement("figure");
  const caption = document.createElement("figcaption");
  const img = document.createElement("img");
  caption.textContent = `${name} · ${label}`;
  img.alt = caption.textContent;
  img.hidden = true;
  const load = () => {
    if (document.hidden) { setTimeout(load, 1000); return; }
    img.src = `api/camera/${encodeURIComponent(name)}/${kind}.jpg?t=${Date.now()}`;
  };
  img.onload = () => {
    img.hidden = false;
    caption.textContent = `${name} · ${label}`;
    setTimeout(load, 200);
  };
  img.onerror = () => {
    caption.textContent = `${name} · ${label}: 아직 없음`;
    img.hidden = true;
    setTimeout(load, 1500);
  };
  figure.append(caption, img);
  load();
  return figure;
}
function renderCameras(names) {
  const box = $("cameras");
  if (box.dataset.names === names.join()) return;
  box.dataset.names = names.join();
  box.replaceChildren(...names.flatMap((name) => [
    cameraView(name, "live", "실시간"), cameraView(name, "input", "마지막으로 모델에 보낸 영상"),
  ]));
}

// ---------- joints ----------
function buildJoints(names) {
  joints.names = names;
  $("joints").replaceChildren(...names.map((name) => {
    const figure = document.createElement("figure");
    const caption = document.createElement("figcaption");
    const label = document.createElement("span");
    const value = document.createElement("b");
    const canvas = document.createElement("canvas");
    label.textContent = name.replace(/^leap_/, "");
    caption.append(label, value);
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", `${name} 실측과 명령`);
    canvas.onpointermove = (event) => {
      const box = canvas.getBoundingClientRect();
      joints.hover = (event.clientX - box.left) / box.width;
      drawJoints();
    };
    canvas.onpointerleave = () => { joints.hover = null; drawJoints(); };
    figure.append(caption, canvas);
    return figure;
  }));
  $("joint_rows").replaceChildren(...names.map((name) => {
    const row = document.createElement("tr");
    row.append(cell(name), cell("", "num"), cell("", "num"), cell("", "num"));
    return row;
  }));
}
const degText = (v) => (v === null || v === undefined ? "—" : `${(v * RAD).toFixed(1)}°`);

function drawJoints() {
  const { rows, plan, dt } = joints;
  if (!rows.length) return;
  const style = getComputedStyle(document.querySelector(".plot"));
  const blue = style.getPropertyValue("--measured"), orange = style.getPropertyValue("--command");
  const end = rows[rows.length - 1].t_ns, start = end - joints.window * 1e9;
  const horizon = plan ? plan.actions.length * dt : 50 * dt;
  const total = end + horizon - start;
  let at = rows[rows.length - 1];
  if (joints.hover !== null) {
    const t = start + joints.hover * total;
    at = rows.reduce((best, r) => (Math.abs(r.t_ns - t) < Math.abs(best.t_ns - t) ? r : best));
  }
  const lastCommand = joints.hover === null ? rows.findLast((r) => r.command)?.command : at.command;
  const future = plan ? plan.actions.map((row, i) => ({ t: plan.t_start_ns + i * dt, row })).filter((p) => p.t >= end) : [];
  const figures = $("joints").children, table = $("joint_rows").children;
  const scale = window.devicePixelRatio || 1;
  joints.names.forEach((_, j) => {
    const measured = at.measured?.[j], command = lastCommand?.[j];
    figures[j].querySelector("b").textContent = `${degText(measured)} / ${degText(command)}`;
    const cells = table[j].children;
    cells[1].textContent = degText(measured);
    cells[2].textContent = degText(command);
    cells[3].textContent = measured == null || command == null ? "—" : degText(command - measured);
    const canvas = figures[j].querySelector("canvas");
    const width = canvas.clientWidth;
    if (!width) return;
    if (canvas.width !== Math.round(width * scale)) { canvas.width = Math.round(width * scale); canvas.height = PLOT_H * scale; }
    const g = canvas.getContext("2d");
    g.setTransform(scale, 0, 0, scale, 0, 0);
    g.clearRect(0, 0, width, PLOT_H);
    let low = Infinity, high = -Infinity;
    const see = (v) => { if (v !== null && v !== undefined) { low = Math.min(low, v); high = Math.max(high, v); } };
    rows.forEach((r) => { see(r.measured?.[j]); see(r.command?.[j]); });
    future.forEach((p) => see(p.row[j]));
    if (low > high) return;
    const pad = Math.max(0, MIN_SPAN_DEG / RAD - (high - low)) / 2 + (high - low) * 0.08;
    low -= pad; high += pad;
    const x = (t) => ((t - start) / total) * width;
    const y = (v) => PLOT_H - 3 - ((v - low) / (high - low)) * (PLOT_H - 6);
    const line = (points, color, dash) => {
      g.strokeStyle = color; g.lineWidth = 2; g.lineJoin = "round"; g.setLineDash(dash || []);
      g.beginPath();
      let open = false;
      points.forEach(([t, v]) => {
        if (v === null || v === undefined) { open = false; return; }
        if (open) g.lineTo(x(t), y(v)); else g.moveTo(x(t), y(v));
        open = true;
      });
      g.stroke();
      g.setLineDash([]);
    };
    g.strokeStyle = "#dfe1e5"; g.lineWidth = 1;
    g.beginPath(); g.moveTo(x(end), 0); g.lineTo(x(end), PLOT_H); g.stroke();
    line(rows.map((r) => [r.t_ns, r.measured?.[j]]), blue);
    line(rows.map((r) => [r.t_ns, r.command?.[j]]), orange);
    line(future.map((p) => [p.t, p.row[j]]), orange, [4, 3]);
    if (joints.hover !== null) {
      g.strokeStyle = "#444a54"; g.lineWidth = 1;
      g.beginPath(); g.moveTo(x(at.t_ns), 0); g.lineTo(x(at.t_ns), PLOT_H); g.stroke();
    }
    g.fillStyle = "#6b717c"; g.font = "10px system-ui, sans-serif";
    g.fillText(`${(high * RAD).toFixed(0)}°`, 2, 10);
    g.fillText(`${(low * RAD).toFixed(0)}°`, 2, PLOT_H - 3);
  });
}

async function refreshJoints() {
  if (joints.busy || document.hidden) return;
  joints.busy = true;
  try {
    let data = await (await fetch(`api/joints?after=${joints.last}`)).json();
    if (joints.run !== data.run) {  // the runner restarted: its row ids start again
      joints.run = data.run;
      joints.rows = [];
      if (joints.last) data = await (await fetch("api/joints?after=0")).json();
    }
    if (joints.names.join() !== data.names.join()) buildJoints(data.names);
    joints.dt = data.dt_ns;
    joints.window = data.window_s;
    joints.plan = data.plan;
    joints.rows.push(...data.rows);
    if (joints.rows.length) {
      const newest = joints.rows[joints.rows.length - 1];
      joints.last = newest.id;
      joints.rows = joints.rows.filter((r) => r.t_ns >= newest.t_ns - data.window_s * 1e9);
    }
    drawJoints();
  } catch { /* app.js reports a lost connection */ } finally { joints.busy = false; }
}
$("joint_table_on").onchange = (event) => {
  $("joint_table").hidden = !event.target.checked;
  $("joints").hidden = event.target.checked;
  $("joints").style.display = event.target.checked ? "none" : "";
};

// ---------- episodes ----------
async function saveLabel(episode, success, note) {
  try {
    await send(`api/episodes/${encodeURIComponent(episode.id)}`, { success, note });
    notice("평가를 저장했습니다.");
    await refresh();
  } catch (error) { notice(`평가를 저장하지 못했습니다: ${error.message}`, true); }
}
function episodeRow(episode) {
  const row = document.createElement("tr");
  const note = document.createElement("input");
  note.type = "text"; note.maxLength = 2000; note.value = episode.note; note.placeholder = "메모";
  note.setAttribute("aria-label", "메모");
  note.onchange = () => saveLabel(episode, episode.success, note.value);
  const result = document.createElement("td");
  [["성공", true], ["실패", false]].forEach(([text, value]) => {
    const button = document.createElement("button");
    button.textContent = text;
    button.setAttribute("aria-pressed", String(episode.success === value));
    button.onclick = () => saveLabel(episode, episode.success === value ? null : value, note.value);
    result.append(button, " ");
  });
  const noteCell = document.createElement("td");
  noteCell.className = "wide";
  noteCell.append(note);
  const reason = { stop: "정지", "runner stopped": "실행기 종료" }[episode.end] ?? episode.end;
  row.append(cell(episode.started_at), cell(episode.chunk_mode ?? "—"),
             cell(episode.prompt, "wide"), cell(`${episode.duration_s.toFixed(1)} s`, "num"),
             cell(reason, reason.startsWith("fault") ? "wide bad" : "wide"), result, noteCell);
  return row;
}
function renderEpisodes(e) {
  $("score").textContent = e.judged
    ? `이 체크포인트: 성공 ${e.succeeded} / 판정 ${e.judged} (${Math.round((100 * e.succeeded) / e.judged)}%)`
    : "이 체크포인트: 판정 없음";
  const score = (s) => s.judged ? `${s.succeeded}/${s.judged}` : "판정 없음";
  $("chunk_scores").textContent = "현재 체크포인트·모드·프롬프트의 성공/판정  ·  "
    + `Blend ${score(e.by_chunk_mode.blend)}  ·  Temporal ${score(e.by_chunk_mode.temporal)}`;
  $("episode_path").textContent = `기록: ${e.path}`;
  const body = $("episodes"), key = JSON.stringify([e.active?.id, e.recent]);
  if (body.dataset.key === key || body.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
  body.dataset.key = key;
  const rows = e.recent.map(episodeRow);
  if (e.active) {
    const row = document.createElement("tr");
    row.append(cell(e.active.started_at), cell(e.active.chunk_mode), cell(e.active.prompt, "wide"),
               cell("", "num"), cell("실행 중"), cell("정지한 뒤 평가"), cell(""));
    rows.unshift(row);
  }
  if (!rows.length) {
    const row = document.createElement("tr");
    const empty = cell("시작을 누르면 에피소드가 하나씩 기록됩니다.", "muted");
    empty.colSpan = 7;
    row.append(empty);
    rows.push(row);
  }
  body.replaceChildren(...rows);
}

function renderPanels(s) {
  renderPrompt(s);
  renderCameras(s.cameras);
  renderEpisodes(s.episodes);
}
setInterval(refreshJoints, 200);
