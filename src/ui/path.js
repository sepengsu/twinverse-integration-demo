"use strict";
// 공정조건 → 가공 경로 → UNIST 실행 작업의 단계, 조건, 경로 그림을 보여 줍니다. app.js가 부릅니다.
const PATH_MODE = "process_path_execution";
const phaseText = {queued:"UNIST에 전달됨",checking:"도달 검사 중",waiting_approval:"작업자 승인 대기",approved:"승인됨",running:"실행 중"};
const phaseOrder = ["queued","checking","waiting_approval","approved","running","completed"];
let site = null; // UNIST가 등록된 구성에서만 채워집니다(작업 범위, 장비 이름).

// UNIST Agent에 G-code를 넘기는 구성. 스핀들과 붙여넣기는 사람이 합니다.
const usesGcode = () => site?.unity_transport === "gcode";
const isPathRun = current => current?.request?.workflow_mode === PATH_MODE;
const digits = (value, count = 0) => value == null ? "—" : Number(value).toLocaleString("ko-KR", {maximumFractionDigits:count});

/** 작업 기록에서 단계별 상태와 결과를 한곳에 모읍니다. */
function pathState(current) {
  const artifacts = current?.state?.artifacts || {}, nodes = Object.values(current?.state?.tasks || {});
  const progress = selectedEvents().filter(event => event.kind === "task_progress" && event.capability === "task_execution").map(event => event.data);
  const result = artifacts.task_result, last = progress.at(-1);
  // 짧게 지나간 단계는 진행 상태로 오지 않을 수 있어, 가장 멀리 간 단계로 판단합니다.
  const reached = Math.max(-1, ...[...progress.map(item => item.phase), ...Object.keys(result?.timestamps || {})].map(phase => phaseOrder.indexOf(phase)));
  return {
    conditions:artifacts.machining_conditions, practice:artifacts.process_plan?.deterministic === true,
    demo:artifacts.process_plan?.cau_report?.metadata?.demo === true, path:artifacts.surface_path, result, last,
    machine:current?.request?.input?.execution_mode === "machine_dry_run",
    gcode:current ? current.request?.input?.execution_mode === "gcode" : usesGcode(), touches:current?.request?.input?.lift_mm === 0,
    uploaded:artifacts.aarb_upload,
    status:name => nodes.find(node => node.capability === name)?.status || "pending",
    passed:phase => reached >= phaseOrder.indexOf(phase),
    ratio:result ? result.progress : last?.progress || 0,
    message:result?.message || current?.state?.errors?.at(-1)?.error || current?.error || (current?.status === "working" ? last?.message : "") || "",
  };
}

function pathLabel(current) {
  const run = pathState(current), {result} = run;
  if (result?.stop_confirmed === false) return "정지 미확인 · 현장에서 확인하세요";
  if (current.status === "working") {
    if (run.status("process_planning") === "working") return "중앙대 답을 기다리는 중";
    if (run.status("surface_path_planning") === "working") return "경로 계산 중";
    return run.last?.phase === "running" ? (run.machine ? "장비 지령 중" : "트윈 실행 중") : phaseText[run.last?.phase] || "UNIST에 요청 중";
  }
  if (current.status === "completed") {
    if (run.gcode) return run.uploaded ? "AARB에 등록됨 · 실행은 UNIST에서" : `G-code 준비됨 · ${site?.aarb ? "AARB에 올리세요" : "UNIST Agent에 붙여넣으세요"}`;
    if (run.demo) return result?.executor === "fake_unity" ? "통합 시연 완료 · 모의 실행기" : "통합 시연 완료 · Unity 트윈";
    const pretend = [run.practice && "중앙대 답", result?.executor === "fake_unity" && "Unity"].filter(Boolean);
    if (result?.machine_motion === "commanded") return "장비 지령 완료 · 현장 확인 필요";
    return pretend.length ? `연습 완료 (${pretend.map(name => `${name} 아님`).join(", ")})` : "트윈 실행 완료";
  }
  if (current.status === "failed" && run.status("process_planning") === "failed") return "멈춤 · 중앙대 공정조건 확인 필요";
  if (result?.status === "rejected_by_operator") return "작업자 거절";
  return statusLabel[current.status] || current.status;
}

function pathStages(run) {
  const {conditions, path, result, passed} = run, execution = run.status("task_execution");
  const working = execution === "working", ended = !["working","pending"].includes(execution);
  const planned = (status, text) => ({completed:["done",text],working:["active","진행 중"],pending:["pending","대기"],blocked:["skipped","실행 안 함"]}[status] || ["failed","멈춤"]);
  const step = (done, active, text, wait) => done ? ["done",text] : working && active ? ["active",wait] : ended && active && execution !== "blocked" ? ["failed","멈춤"] : [ended ? "skipped" : "pending", ended ? "실행 안 함" : "대기"];
  if (run.gcode) {
    const byHand = text => [path ? "active" : "pending", path ? text : "대기"];
    return [
      ["공정조건", ...planned(run.status("process_planning"), conditions ? `S${digits(conditions.spindle_speed_rpm)} · F${digits(conditions.feed_rate_mm_min)}` : "받음")],
      ["G-code", ...planned(run.status("surface_path_planning"), path ? `${path.pass_count}줄 · ${digits(path.path_length_mm)} mm` : "받음")],
      ...(site?.aarb ? [
        ["AARB에 올리기", ...(run.uploaded ? ["done", "등록됨"] : byHand("아래 버튼"))],
        ["스핀들 켜고 실행", ...byHand(run.touches ? "UNIST에서 사람이" : "닿지 않아 꺼도 됨")],
      ] : [
        ["스핀들 켜기", ...byHand(run.touches ? "사람이 직접" : "닿지 않아 꺼도 됨")],
        ["UNIST Agent", ...byHand("G-code 붙여넣기")],
      ]),
      ["스핀들 끄기", ...byHand("끝나면 사람이 직접")],
    ];
  }
  const at = phase => result?.timestamps?.[phase] ? time(result.timestamps[phase]) : "완료";
  return [
    ["공정조건", ...planned(run.status("process_planning"), conditions ? `${run.practice && !run.demo ? "연습용 " : ""}S${digits(conditions.spindle_speed_rpm)} · F${digits(conditions.feed_rate_mm_min)}` : "받음")],
    ["가공 경로", ...planned(run.status("surface_path_planning"), path ? `${path.pass_count ? `${path.pass_count}줄` : `점 ${path.targets.length}개`} · ${digits(path.path_length_mm)} mm` : "받음")],
    ["도달 검사", ...step(passed("waiting_approval"), !passed("waiting_approval"), "통과", "Unity에서 검사 중")],
    ["작업자 승인", ...step(passed("approved"), passed("waiting_approval"), at("approved"), "UNIST PC에서 승인 대기")],
    [run.machine ? "실제 장비 지령" : "트윈 실행", ...step(passed("completed"), passed("approved"), `${digits(result?.executed_seconds, 1)}초`, `${digits(run.ratio * 100)}%`)],
  ];
}

function renderPathExecution(current) {
  const run = pathState(current), {conditions} = run;
  $("film-id").textContent = current?.global_task_id || "작업 대기";
  $("execution-status").textContent = current ? pathLabel(current) : "작업 대기";
  $("execution-status").classList.toggle("failed", current?.status === "failed");
  $("execution-route").textContent = run.gcode ? `중앙대 공정조건 → 성균관대 G-code → ${site?.aarb ? "AARB 서버에 올리기 → UNIST에서 스핀들 켜고 실행" : "사람이 스핀들 켜기 → UNIST Agent 실행"} → 스핀들 끄기`
    : "중앙대 공정조건 → 성균관대 가공 경로 → UNIST 작업자 승인 → 실행";
  $("execution-stages").innerHTML = pathStages(run).map(([name,state,text], i) => `<div class="execution-step ${state}"><span>${state === "done" ? "✓" : i + 1}</span><strong>${name}</strong><small>${escapeHtml(text)}</small></div>`).join("");
  $("preview-progress").style.width = `${Math.round(run.ratio * 100)}%`;
  const facts = [];
  if (run.result) facts.push(["최종 오차", finalError(run.result)], ["정지 판정", stopSummary(run.result)]);
  if (conditions) facts.push(["조건 출처", conditions.source], ...conditions.adjustments.map(text => ["조정", text]));
  if (run.gcode && run.path) facts.push(["높이", run.touches ? "시편에 닿습니다. 스핀들이 돌고 있는지 먼저 보세요." : `시편 위 ${digits(current.request.input.lift_mm, 3)} mm에서만 움직입니다.`],
    ["시작 전", "공구를 시편보다 높은 곳에 두세요. 첫 줄은 지금 위치에서 시작점까지 곧바로 갑니다."]);
  if (run.uploaded) facts.push(["AARB 등록", `${run.uploaded.program_id} · ${run.uploaded.name}`]);
  if (run.message) facts.push([current.status === "failed" ? "이유" : "상태", run.message]);
  $("execution-facts").innerHTML = facts.length ? facts.map(([name,text]) => `<span><b>${name}</b> ${escapeHtml(text)}</span>`).join("") : current ? "중앙대에 공정조건을 요청했습니다." : "작업을 실행하면 단계마다 결과가 표시됩니다.";
  $("cau-result").hidden = true;
  $("cancel-run").hidden = current?.status !== "working";
}

function renderCauDecision(report) {
  const meta = report?.metadata, rows = report?.table?.rows;
  const view = $("cau-demo-result");
  view.hidden = !meta?.demo;
  if (view.hidden) return;
  const planning = Array.isArray(rows) && rows.length > 0;
  $("cau-limits").textContent = planning && meta.limits_text ? "적용 조건  " + meta.limits_text : "";
  $("cau-excluded").textContent = Object.entries(meta.excluded || {}).map(([id, reasons]) =>
    "제외 " + id + " · " + reasons.join(", ")).join("\n");
  $("cau-rows").closest("table").hidden = !planning;
  if (!planning) {
    $("cau-decision").textContent = "중앙대 데모 · " + (report.messages.at(-1)?.content || "조회 완료");
    $("cau-rows").replaceChildren();
    return;
  }
  $("cau-decision").textContent = `합성 데이터 · 후보 ${meta.selected} 선택 · ${meta.reason} (후보 ${rows.length}개)`;
  $("cau-rows").innerHTML = rows.map(row => {
    const selected = row.candidate === meta.selected;
    const values = [row.spindle_speed_rpm, row.feed_rate_mm_min, row.depth_mm, row.chip_load_mm_tooth, row.ra_um, row.mrr_mm3_min];
    return `<tr class="${selected ? "selected" : ""}"><th>${escapeHtml(row.candidate)}${selected ? " ✓" : ""}</th>${values.map(value => `<td>${digits(value, 4)}</td>`).join("")}</tr>`;
  }).join("");
}

/** 연결된 기관이 무엇으로 답하는지 카드에 적습니다. */
function renderSiteCards() {
  const health = id => agents.find(agent => agent.id === id)?.health || {};
  const cau = health("cau_process"), unity = health("unist_task").unity;
  const source = {dummy:"연습용 숫자",demo:"규칙 기반 · 합성 데이터",llm:"LLM Agent"}[cau.backend];
  $("load-al6061").hidden = cau.backend !== "demo";
  document.querySelector("#agent-cau_process .agent-role").textContent = `공정조건${source ? ` · ${source}` : ""}`;
  document.querySelector("#agent-skku_robot .agent-role").textContent = "가공 경로 계산";
  document.querySelector("#agent-unist_task .agent-role").textContent = unity ? unity.instances > 1 ? "실행기 중복 연결" : unity.connected ? `${unity.executor === "fake_unity" ? "모의 실행기" : "Unity"} 연결됨` : "Unity에서 Play를 누르세요" : "Unity 트윈 · 작업자 승인";
  $("unity-live").textContent = unity?.connected ? (unity.executor === "fake_unity" ? "연습용 가짜 Unity" : "UNIST Unity 연결됨") : "UNIST Unity 대기";
  $("unity-live").classList.toggle("connected", Boolean(unity?.connected));
  if (unity?.transport === "tcp" && unity.connected) {
    $("unity-live").textContent = unity.executor === "fake_unity" ? "TCP 모의 실행기 연결됨" : "UNIST Unity · TCP 연결됨";
  }
  if (usesGcode()) {
    const card = $("agent-unist_task");
    card.querySelector(".agent-role").textContent = site?.aarb ? "AARB 서버로 G-code를 받음" : "사람이 G-code를 붙여넣음"; card.querySelector(".agent-status").textContent = "UNIST 쪽";
    $("unity-live").hidden = true; $("film-mode").textContent = "G-code 전달";
  }
  $("machine-option").disabled = cau.backend === "demo" || !health("unist_task").machine_run_allowed;
  if ($("machine-option").disabled) $("execution-mode").value = "unity_simulation";
  $("film-mode").textContent = unity?.executor === "fake_unity" ? "모의 실행" : unity?.connected ? "Unity 트윈" : "연결 확인 중";
  $("machine-option").textContent = "실제 장비 비접촉 실행" + (cau.backend === "demo" ? " (데모에서 사용 불가)" : health("unist_task").machine_run_allowed ? "" : " (UNIST에서 막아 둠)");
}

function pathNodeText(id, current) {
  const run = pathState(current), {conditions, path} = run;
  if (id === "cau_process" && conditions) return `추천 S${digits(conditions.recommended.spindle_speed_rpm)} · F${digits(conditions.recommended.feed_rate_mm_min)}`;
  if (id === "skku_robot" && path) return `경로 ${digits(path.path_length_mm)} mm · 약 ${digits(path.estimated_seconds)}초`;
  if (id === "cau_process" && run.status("process_planning") === "failed") return "공정조건 확인 필요";
  if (["skku_robot","unist_task"].includes(id) && run.status(id === "skku_robot" ? "surface_path_planning" : "task_execution") === "blocked") return "실행 안 함";
  if (id === "unist_task" && run.gcode) return run.uploaded ? "등록됨 · 실행 대기" : path ? site?.aarb ? "올리기 전" : "G-code를 붙여넣으세요" : "대기";
  if (id === "unist_task" && run.status("task_execution") !== "pending") return pathLabel(current);
  return null;
}

// ---- 입력 ----
document.getElementById("load-al6061").addEventListener("click", () => {
  const preset = {material:"AL6061", part:"specimen_01", "cau-objective":"", "cau-thread":"",
    "x-min":-4, "x-max":4, "y-min":0, "y-max":5, "step-over":5, approach:10,
    "execution-mode":"unity_simulation", goal:"AL6061 가공 조건을 비교하고 왕복 경로를 트윈에서 시연합니다."};
  for (const [id, value] of Object.entries(preset)) $(id).value = value;
});

function fillPathForm() {
  const {limits} = site;
  for (const [id, value] of [["x-min",limits.x_min_mm],["x-max",limits.x_max_mm],["y-min",limits.y_min_mm],["y-max",limits.y_max_mm]]) {
    const axis = id[0];
    $(id).value = value; $(id).min = limits[`${axis}_min_mm`]; $(id).max = limits[`${axis}_max_mm`];
  }
  $("approach").max = limits.z_max_mm;
  if (!usesGcode()) return;
  $("mode-field").hidden = $("approach-field").hidden = true; $("lift-field").hidden = false; $("step-over").value = 2.5;
  document.querySelector(`#workflow-mode [value="${PATH_MODE}"]`).textContent = `공정조건 → G-code → ${site?.aarb ? "UNIST AARB" : "UNIST Agent"}`;
  $("goal").value = "평면 시편을 일정한 간격으로 훑는 G-code를 만듭니다.";
  $("path-note").textContent = "앞에서 로봇을 바라볼 때 시편의 왼쪽 위 모서리가 0이고, X는 앞으로, Y는 오른쪽으로 커집니다. 로봇팔만 움직입니다.";
}
function pathInput() {
  const number = id => Number($(id).value);
  return {
    material:$("material").value.trim() || null,
    region:{x_min_mm:number("x-min"),x_max_mm:number("x-max"),y_min_mm:number("y-min"),y_max_mm:number("y-max")},
    step_over_mm:number("step-over"), approach_height_mm:number("approach"),
    ...(usesGcode() ? {execution_mode:"gcode", lift_mm:number("lift")} : {execution_mode:$("execution-mode").value}),
  };
}

document.getElementById("upload-gcode").addEventListener("click", async () => {
  if (pathState(workflow()).touches && !confirm("시편에 닿는 G-code입니다. UNIST의 AARB 서버에 올릴까요?")) return;
  $("upload-gcode").disabled = true; error("");
  try { const {program_id} = await api(`workflows/${encodeURIComponent(selectedRun)}/upload`, {method:"POST"}); toast(`AARB 서버에 등록했습니다. ${program_id}`); }
  catch (exc) { error(exc.message); }
  await refreshSnapshot();
});
document.getElementById("copy-gcode").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("gcode").textContent); toast("G-code를 복사했습니다. UNIST Agent에 붙여넣으세요."); }
  catch (_) { getSelection().selectAllChildren($("gcode")); toast("Ctrl+C를 눌러 복사하세요."); }
});

// ---- 경로 그림 ----
function pathTrace(current) {
  const final = current?.state?.artifacts?.task_result?.trace;
  if (final?.length) return final;
  const points = [];
  for (const {kind, data} of selectedEvents()) if (kind === "task_progress" && data?.trace?.length) { points.splice(data.trace_offset); points.push(...data.trace); }
  return points;
}
function finalError(result) {
  return result.final_error_mm == null ? "측정값 없음" : `${digits(result.final_error_mm, 4)} mm`;
}
function stopSummary(result) {
  if (result.stop_confirmed == null) return result.operator_approved === false ? "실행 전 종료" : "확인 불가";
  const label = result.stop_confirmed ? "확인" : "미확인 · 현장 확인 필요";
  return `${label} · 대기점 ${digits(result.pending_after_stop)}개 · ${digits(result.rpm_after_stop, 4)} rpm`;
}
function pathRows(current) {
  const {conditions, path, result} = pathState(current), rows = [];
  const change = (from, to, unit) => from === to ? `${digits(to)} ${unit}` : `${digits(from)} → ${digits(to)} ${unit}`;
  if (conditions) rows.push(["이송속도", change(conditions.recommended.feed_rate_mm_min, conditions.feed_rate_mm_min, "mm/min")], ["스핀들", change(conditions.recommended.spindle_speed_rpm, conditions.spindle_speed_rpm, "rpm")]);
  if (path) rows.push(["경로 길이", `${digits(path.path_length_mm, 1)} mm`], ["예상 시간", `${digits(path.estimated_seconds, 1)}초`]);
  if (result) rows.push(
    ["최종 오차", finalError(result)], ["정지 판정", stopSummary(result)],
    ["실행 시간", result.executed_seconds == null ? "—" : `${digits(result.executed_seconds, 1)}초`],
    ["계획과 최대 차이", result.max_deviation_mm == null ? "—" : `${digits(result.max_deviation_mm, 3)} mm`],
    ["관절 여유", result.min_joint_margin_deg == null ? "—" : `${digits(result.min_joint_margin_deg, 1)}°`],
    ["실행한 곳", {unity:"UNIST Unity 트윈",fake_unity:"연습용 대역 (Unity 아님)",none:"실행 안 함"}[result.executor]],
    ["실제 장비", {none:"지령 없음",commanded:"지령 보냄 · 현장 확인 필요",unknown:"확인 못 함 · 현장 확인 필요"}[result.machine_motion]]);
  return rows;
}
const niceStep = (span, room) => [1,2,5,10,20,50,100,200,500].find(step => span / step <= Math.max(2, room)) || 1000;

function renderPathView(current) {
  const plan = (pathState(current).path?.targets || []).map(target => target.position), trace = pathTrace(current);
  $("path-rows").innerHTML = pathRows(current).map(([name,text]) => `<div><dt>${name}</dt><dd>${escapeHtml(text)}</dd></div>`).join("");
  const {uploaded, path} = pathState(current), gcode = path?.gcode || "", upload = $("upload-gcode");
  $("gcode-box").hidden = !gcode;
  upload.hidden = !site?.aarb; upload.disabled = Boolean(uploaded); upload.textContent = uploaded ? "등록됨 ✓" : "AARB에 올리기";
  if ($("gcode").textContent !== gcode) $("gcode").textContent = gcode;
  const box = $("path-plot"), width = box.clientWidth, height = box.clientHeight;
  $("path-tip").hidden = true;
  $("path-legend").hidden = !plan.length;
  if (!plan.length || !width || !height) { box.innerHTML = '<p class="path-empty">성균관대가 경로를 보내면 여기에 그려집니다.</p>'; return; }

  const focus = document.body.classList.contains("presentation");
  document.querySelector(".limit-key").parentElement.hidden = focus;
  const limits = focus ? null : site?.limits, spots = [...plan, ...trace.map(point => point.slice(1))];
  const xs = spots.map(point => point[0]), ys = spots.map(point => point[1]);
  if (limits) { xs.push(limits.x_min_mm, limits.x_max_mm); ys.push(limits.y_min_mm, limits.y_max_mm); }
  const low = [Math.min(...xs), Math.min(...ys)], high = [Math.max(...xs), Math.max(...ys)];
  if (focus) for (let i=0;i<2;i++) {low[i]-=1;high[i]+=1;}
  const pad = {left:44,right:14,top:22,bottom:34}, span = [Math.max(high[0]-low[0],1), Math.max(high[1]-low[1],1)];
  const scale = Math.min((width-pad.left-pad.right)/span[0], (height-pad.top-pad.bottom)/span[1]);
  if (scale <= 0) return;
  const left = pad.left + (width-pad.left-pad.right-span[0]*scale)/2, base = height - pad.bottom - (height-pad.top-pad.bottom-span[1]*scale)/2;
  const px = x => left + (x-low[0])*scale, py = y => base - (y-low[1])*scale;
  const line = points => points.map(([x,y]) => `${px(x).toFixed(1)},${py(y).toFixed(1)}`).join(" ");
  const ticks = (axis, gap) => { const step = niceStep(span[axis], span[axis]*scale/gap), list = []; for (let v = Math.ceil(low[axis]/step)*step; v <= high[axis]+1e-6; v += step) list.push(v); return list; };
  const x0 = px(low[0]), x1 = px(high[0]), y0 = py(low[1]), y1 = py(high[1]);
  const last = trace.at(-1), start = trace[0] || [0, ...plan[0]];
  const dot = (point, name) => `<circle cx="${px(point[1])}" cy="${py(point[2])}" r="5" class="path-dot"/><text x="${px(point[1])}" y="${py(point[2])-10}" class="path-label" text-anchor="middle">${name}</text>`;
  box.innerHTML = `<svg width="${width}" height="${height}" role="img" aria-label="위에서 본 가공 경로. 가로 X, 세로 Y, 단위 mm">
    ${ticks(0,56).map(v => `<line x1="${px(v)}" x2="${px(v)}" y1="${y1}" y2="${y0}" class="path-grid"/><text x="${px(v)}" y="${y0+16}" text-anchor="middle" class="path-tick">${v}</text>`).join("")}
    ${ticks(1,30).map(v => `<line x1="${x0}" x2="${x1}" y1="${py(v)}" y2="${py(v)}" class="path-grid"/><text x="${x0-8}" y="${py(v)+4}" text-anchor="end" class="path-tick">${v}</text>`).join("")}
    <text x="${x1}" y="${y0+30}" text-anchor="end" class="path-tick">X (mm)</text><text x="${x0-8}" y="${y1-8}" text-anchor="end" class="path-tick">Y</text>
    ${limits ? `<rect x="${px(limits.x_min_mm)}" y="${py(limits.y_max_mm)}" width="${(limits.x_max_mm-limits.x_min_mm)*scale}" height="${(limits.y_max_mm-limits.y_min_mm)*scale}" class="path-limit"/>` : ""}
    <polyline points="${line(plan)}" class="path-plan"/>
    ${trace.length ? `<polyline points="${line(trace.map(point => point.slice(1)))}" class="path-trace"/>` : ""}
    ${last ? dot(last, current.status === "working" ? "지금" : current.status === "completed" ? "끝" : "멈춘 곳") : dot(start, "시작")}
    <circle r="6" class="path-hover" visibility="hidden"/></svg>`;

  // 가장 가까운 점의 값을 보여 줍니다. 실행 기록이 있으면 실행 기록, 없으면 계획한 점입니다.
  const targets = trace.length ? trace : plan.map(point => [null, ...point]), svg = box.firstElementChild, ring = svg.querySelector(".path-hover");
  svg.addEventListener("pointermove", event => {
    const {offsetX:x, offsetY:y} = event;
    const near = targets.reduce((best, point) => { const gap = Math.hypot(px(point[1])-x, py(point[2])-y); return gap <= best.gap ? {gap, point} : best; }, {gap:28});
    $("path-tip").hidden = !near.point; ring.setAttribute("visibility", near.point ? "visible" : "hidden");
    if (!near.point) return;
    const [seconds, ...position] = near.point, tip = $("path-tip");
    ring.setAttribute("cx", px(position[0])); ring.setAttribute("cy", py(position[1]));
    tip.textContent = `X ${position[0].toFixed(1)}  Y ${position[1].toFixed(1)}  Z ${position[2].toFixed(1)} mm${seconds == null ? " · 계획" : ` · ${seconds.toFixed(1)}초`}`;
    tip.style.left = `${Math.min(px(position[0])+14, width-tip.offsetWidth-4)}px`; tip.style.top = `${Math.max(4, py(position[1])-34)}px`;
  });
  svg.addEventListener("pointerleave", () => { $("path-tip").hidden = true; ring.setAttribute("visibility", "hidden"); });
}
