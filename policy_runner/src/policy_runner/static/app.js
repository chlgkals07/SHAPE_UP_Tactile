const $ = (id) => document.getElementById(id);
const ms = (v) => (v === null || v === undefined ? "—" : `${Math.round(v)} ms`);
const deg = (v) => (v === null || v === undefined ? "—" : `${v.toFixed(1)}° (최대 관절)`);
const HAND_CLASS = { live: "ok", hold: "warn", release: "bad" };

function renderHand(h) {
  $("hand_mode").textContent = h.mode ?? "feedback 없음";
  $("hand_mode").className = HAND_CLASS[h.mode] ?? "bad";
  $("hand_age").textContent = ms(h.age_ms);
  const clips = h.clips;
  $("hand_clips").textContent = clips?.rows
    ? `${clips.rows}행 · 최대 ${clips.max_deg.toFixed(2)}° (${clips.joint})` : "없음";
  $("hand_limited").textContent = deg(h.limited_deg);
  $("hand_lag").textContent = deg(h.lag_deg);
}

function renderTicks(t) {
  const total = t.send + t.late + t.hold;
  const hold = total ? Math.round((100 * t.hold) / total) : 0;
  $("ticks").textContent = `보냄 ${t.send} · late ${t.late} · hold ${t.hold} (${hold}%)`;
}

function cell(text, cls) {
  const td = document.createElement("td");
  td.textContent = text;
  if (cls) td.className = cls;
  return td;
}

function renderStreams(streams) {
  const body = $("streams");
  body.replaceChildren();
  for (const [name, s] of Object.entries(streams)) {
    const over = s.obs_age_ms !== null && s.obs_age_ms > s.max_age_ms;
    const row = document.createElement("tr");
    row.append(
      cell(name),
      cell(s.status, s.status === "ok" ? "ok" : s.status === "error" ? "bad" : "warn"),
      cell(s.hz.toFixed(1), "num"),
      cell(s.age_s === null ? "—" : ms(s.age_s * 1000), "num"),
      cell(`${ms(s.obs_age_ms)} / ${ms(s.max_age_ms)}`, over ? "num bad" : "num"),
    );
    body.append(row);
  }
}

function render(s) {
  renderPanels(s);
  $("offline").style.display = "none";
  $("state").textContent = s.state;
  $("state").className = `badge ${s.state}`;
  const prep = s.pregrasp;
  $("pregrasp").hidden = !prep;
  if (prep) {
    const feedback = prep.error_deg === null ? "실측 피드백 대기 중"
      : `최대 오차 ${prep.joint} ${prep.error_deg.toFixed(1)}° / 허용 ±${prep.tolerance_deg}°`;
    $("pregrasp").textContent = `LEAP 시작 자세 복귀 중 · ${feedback} · `
      + `유지 ${ms(prep.stable_ms)} / ${ms(prep.settle_ms)} · 남은 시간 ${ms(Math.max(0, prep.timeout_ms - prep.elapsed_ms))}`;
  }
  const MODE_LABEL = {
    dry_run: "dry-run (보내지 않음)",
    hand: "손 UDP만 보냄",
    arm: "팔만 보냄 (OMY)",
    live: "팔 + 손 실동작",
  };
  $("mode").textContent = MODE_LABEL[s.mode] ?? s.mode;
  $("endpoint").textContent = s.endpoint;
  $("checkpoint").textContent = s.checkpoint;
  $("server_checkpoint").textContent = s.server_checkpoint ?? "—";
  $("prompt").textContent = s.prompt || "—";
  $("connected").textContent = s.infer.connected ? "연결됨" : "끊김";
  $("connected").className = s.infer.connected ? "ok" : "bad";
  $("rtt").textContent = ms(s.infer.rtt_ms);
  $("infer").textContent = ms(s.infer.infer_ms);
  const c = s.chunk;
  $("chunk").textContent = c.id ? `#${c.id}  행 ${c.row} / ${c.of}${c.active ? "" : " (끝남)"}` : "—";
  $("chunk_age").textContent = ms(c.age_ms);
  const next = s.infer.ready ? "준비 완료" : s.infer.waiting ? "추론 중" : "대기";
  $("prefetch").textContent = c.prefetch_steps ? `${c.prefetch_steps}틱 전 · ${next}` : "꺼짐";
  const method = c.chunk_mode === "temporal"
    ? `Temporal · 시작 시 ${c.ensemble_size}청크` : `Blend · 혼합 ${c.blended}행`;
  $("handoff").textContent = c.active ? `시작 +${c.offset}행 · ${method}` : c.chunk_mode;
  $("sent").textContent = String(s.sent.sent);
  renderTicks(s.ticks);
  renderHand(s.hand);
  renderStreams(s.streams);
  const list = $("problems");
  list.replaceChildren(...(s.problems.length ? s.problems : ["없음"]).map((p) => {
    const li = document.createElement("li");
    li.textContent = p;
    return li;
  }));
  $("trace").textContent = `trace: ${s.trace}`;
  $("arm").disabled = s.state !== "READY";
  $("disarm").disabled = !["PREGRASP", "RUNNING", "HOLD"].includes(s.state);
  $("reset").disabled = s.state !== "FAULT";
}

async function refresh() {
  try {
    const reply = await fetch("api/state");
    render(await reply.json());
  } catch {
    $("offline").style.display = "inline";
  }
}

async function post(path) {
  const reply = await fetch(path, { method: "POST" });
  render(await reply.json());
}

$("arm").onclick = () => post("api/arm");
$("disarm").onclick = () => post("api/disarm");
$("reset").onclick = () => post("api/reset");
window.addEventListener("load", refresh);
setInterval(refresh, 500);
