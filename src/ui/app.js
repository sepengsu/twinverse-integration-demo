"use strict";
// Supervisor API의 작업 상태와 A2A 통신 이벤트를 읽어 대시보드에 표시합니다.
const $ = id => document.getElementById(id);
const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const statusLabel = {pending:"대기",working:"진행 중",completed:"완료",failed:"실패",blocked:"선행 작업 실패",input_required:"입력 필요",accepted:"접수됨",canceled:"취소됨",rejected:"거절됨"};
const names = {supervisor:"Supervisor",cau_process:"중앙대",skku_robot:"성균관대",unist_task:"UNIST",user:"사용자",unity:"Unity"};
const labels = {workflow_started:"워크플로 시작",delegation_started:"작업 요청 준비",http_request:"요청 전송",http_response:"응답 수신",task_received:"A2A 작업 결과",artifact_saved:"결과물 저장",payload_transformed:"로봇 작업으로 변환",delegation_failed:"에이전트 통신 실패",workflow_finished:"워크플로 종료",cancel_requested:"중지 요청",conditions_chosen:"공정조건을 직접 고름"};
const capabilityNames = {robot_path_planning:"로봇 경로 계획",robot_state_query:"로봇 상태 조회",path_validation:"경로 검증",process_planning:"공정 계획",equipment_selection:"설비 선택",process_information:"공정 정보 조회",surface_path_planning:"가공 경로 계산",slot_milling:"슬롯 G-code",task_execution:"UNIST 실행",gcode_upload:"AARB에 G-code 올리기"};
const defaultGoals = {process_path_execution:"평면 시편 위를 일정한 간격으로 지나가는 비접촉 경로를 실행합니다.",robot_path_planning:"출발 개체에서 목적 개체까지 로봇 경로를 계획합니다.",process_then_robot:"부품의 공정 계획을 생성하고 필요한 로봇 운반 경로를 계획합니다.",robot_state_query:"로봇과 장면의 현재 상태를 조회합니다.",path_validation:"로봇 경로 요청의 검증 상태를 확인합니다.",process_planning:"부품의 공정 계획을 생성합니다.",equipment_selection:"부품의 공정에 사용할 설비를 선택합니다.",process_information:"지원하는 공정과 기능 정보를 조회합니다."};
let previewWanted = true;
let followLive = true;
let snapshot = {workflows:[],events:[],cursor:0}, agents = [], selectedRun = null, selectedEvent = null;
let selectedAgent = null, selectedArtifact = "robot_plan", filter = "all", tab = "payload", refreshTimer, toastTimer, snapshotBusy = false, snapshotAgain = false, stream;
Object.assign(labels, {plan_published:"경로 계획 발행",unity_waiting:"Unity 승인 대기",unity_accepted:"Unity 명령 승인",unity_running:"Unity 경로 재생",unity_completed:"Unity 재생 완료",unity_failed:"Unity 확인·재생 실패"});
const homeTab = current => isPathRun(current) ? "path" : "payload";
function completionLabel(row) {
  if (!row) return "작업 대기";
  if (isPathRun(row)) return pathLabel(row);
  if (row.status === "completed") return row.unity?.status === "completed" ? (row.unity.playback_kind === "joint_waypoint_simulation" ? "관절 시뮬레이션 완료" : "TCP 경로 재생 완료") : row.state?.artifacts?.robot_plan ? "계획 발행 완료" : row.state?.artifacts?.process_plan ? "공정 계획 완료" : "기능 실행 완료";
  if (row.status === "working" && row.unity) return {pending:"Unity 승인 대기",accepted:"Unity 승인 확인",running:"Unity 경로 재생 중"}[row.unity.status] || "처리 중";
  return statusLabel[row.status] || row.status;
}
function renderExecution(current) {
  if (site) renderSiteCards();
  const reports = current?.state?.artifacts;
  renderCauDecision(reports?.process_plan?.cau_report ?? reports?.process_information?.cau_report ?? reports?.equipment_selection?.cau_report);
  if (current ? isPathRun(current) : $("workflow-mode").value === PATH_MODE) { renderPathExecution(current); return; }
  $("cancel-run").hidden = true;
  // MCP 경로 발행, Unity 명령 승인, 로컬 재생을 서로 다른 진행 단계로 보여줍니다.
  const plan = current?.state?.artifacts?.robot_plan, unity = current?.unity;
  $("execution-status").textContent = completionLabel(current);
  const requested = current?.request?.metadata?.unity_preview === true;
  const direct = current ? current.request.workflow_mode === "direct" : $("workflow-mode").value === "direct";
  const capability = current?.request?.capability || $("capability").value;
  const nodes = Object.values(current?.state?.tasks || {});
  const routeNames = nodes.map(node => names[node.assigned_agent_id] || agents.find(agent => agent.id === node.assigned_agent_id)?.name || names[current?.request?.agent_id] || node.capability);
  $("execution-route").textContent = direct ? `직접 실행 · Supervisor → ${routeNames[0] || names[$("target-agent").value] || capabilityNames[capability] || capability}${capability === "robot_path_planning" ? " → Twinverse → Unity" : ""}` : "공정 후 로봇 경로 · Supervisor → 중앙대 → Supervisor → 성균관대 → Twinverse → Unity";
  const expectedNodes = nodes.length ? nodes : direct ? [{capability}] : [{capability:"process_planning"},{capability:"robot_path_planning"}];
  const stages = expectedNodes.map(node => [node.capability === "robot_path_planning" ? "경로 발행" : capabilityNames[node.capability] || node.capability, {completed:"done",working:"active",failed:"failed",input_required:"failed"}[node.status] || "pending"]);
  if (expectedNodes.some(node => node.capability === "robot_path_planning")) stages.push(
    ["Unity 승인",unity?.accepted_command_ids?.length === unity?.expected_command_ids?.length && unity?.accepted_command_ids?.length ? "done" : requested && plan ? "active" : requested ? "pending" : "skipped"],
    ["경로 재생",unity?.status === "completed" ? "done" : unity?.status === "running" ? "active" : unity?.status === "failed" ? "failed" : requested ? "pending" : "skipped"]);
  $("execution-stages").innerHTML = stages.map(([name,state],i) => `<div class="execution-step ${state}"><span>${state === "done" ? "✓" : i+1}</span><strong>${name}</strong><small>${{done:"확인됨",active:"진행 중",pending:"대기",skipped:"선택 안 함",failed:"실패"}[state]}</small></div>`).join("");
  const progress = Math.round((unity?.progress || 0)*100);
  $("preview-progress").style.width = `${progress}%`;
  const collision = plan?.validation?.collision_free;
  const collisionText = collision === true && plan.validation.collision_check === "passed" ? "충돌 검사 통과" : collision === false ? "충돌 검사 실패" : "충돌 검사 미실행";
  $("execution-facts").innerHTML = current ? `<span><b>경로</b> ${escapeHtml(plan ? `${plan.source} → ${plan.destination}` : "생성 대기")}</span><span><b>타깃</b> 계획 ${plan?.targets?.length || 0} / Unity ${unity?.waypoint_count || 0}</span><span><b>이번 작업 명령</b> ${unity?.accepted_command_ids?.length || 0} / ${unity?.expected_command_ids?.length || 0} 승인</span><span class="validation-note">${collisionText}</span><span><b>재생</b> ${progress}% ${unity?.playback_kind === "joint_waypoint_simulation" ? "관절 시뮬레이션" : "TCP 경로 미리보기"}</span>${unity?.message ? `<span class="runtime-message">${escapeHtml(unity.message)}</span>` : ""}` : "새 작업을 실행하면 경로 발행과 Unity 확인 결과가 표시됩니다.";
  if (current && !expectedNodes.some(node => node.capability === "robot_path_planning")) $("execution-facts").innerHTML = `<span><b>기능</b> ${escapeHtml(capabilityNames[capability] || capability)}</span><span><b>결과물</b> ${escapeHtml(Object.keys(current.state?.artifacts || {}).join(", ") || "응답 대기")}</span>`;
  const connected = snapshot.unity_runtime?.connected;
  if (!site) {
    $("unity-live").textContent = connected ? "Unity 연결됨" : "Unity 응답 대기";
    $("unity-live").classList.toggle("connected", Boolean(connected));
  }
  renderCauResult(current);
}

function renderCauResult(current) {
  // CAU가 반환한 설비 ID와 SKKU로 실제 전송한 목적지가 같은지 확인해 표시합니다.
  const plan = current?.state?.artifacts?.process_plan;
  $("cau-result").hidden = !plan;
  if (!plan) return;
  const operations = plan.operations || [], total = operations.reduce((sum,operation) => sum + Number(operation.estimated_duration_seconds || 0),0);
  const processNode = Object.values(current.state?.tasks || {}).find(node => node.capability === "process_planning");
  const producer = processNode?.assigned_agent_id || selectedEvents().find(event => event.kind === "artifact_saved" && event.data?.artifact_type === "process_plan")?.source;
  const dummy = agents.find(agent => agent.id === producer)?.mode === "dummy";
  $("cau-result-title").textContent = `${agentName(producer)} 공정 계획`;
  $("cau-result-title").title = `계획 ${plan.plan_id} · 부품 ${plan.part_id}`;
  $("cau-operations").innerHTML = operations.map(operation => `<span class="cau-operation" title="${escapeHtml(operation.description)}">${escapeHtml({load:"투입",machining:"가공",unload:"배출"}[operation.name] || operation.name)} <b>${escapeHtml(operation.estimated_duration_seconds)}초</b></span>`).join('<span class="operation-arrow">→</span>');
  $("cau-estimate").textContent = `${dummy ? "Dummy 예제" : "계획 기준"} · 예상 합계 ${total}초`;
  const transformed = selectedEvents().findLast(event => event.kind === "payload_transformed" && event.data?.from_artifact === "process_plan");
  const posted = transformed && selectedEvents().findLast(event => event.kind === "http_request" && event.target === transformed.target && event.task_node_id === transformed.task_node_id && event.data?.method === "POST");
  const sentRequest = posted?.data?.body?.message?.parts?.map(part => part.data).find(data => data?.request_id === transformed.data?.request?.request_id);
  const destination = sentRequest?.input?.destination ?? transformed?.data?.request?.input?.destination;
  const same = Boolean(destination && destination === plan.machine_id);
  const linked = Boolean(same && sentRequest);
  $("cau-machine").textContent = plan.machine_id;
  $("skku-destination").textContent = destination || "로봇 요청 없음";
  $("cau-handoff").classList.toggle("linked", linked);
  $("cau-handoff").classList.toggle("mismatch", Boolean(destination && !same));
  $("handoff-arrow").textContent = destination ? "→ Supervisor 변환 →" : "→ 협업 옵션에서 연결 →";
  $("handoff-status").textContent = linked ? "✓ 동일 설비 전송 확인" : destination ? same ? "로봇 요청 준비" : "목적지 불일치" : "CAU 단독 실행";
}

async function api(path, options = {}) {
  const response = await fetch(`/dashboard/api/${path}`, {...options, cache:"no-store"});
  const data = await response.json();
  if (!response.ok) throw new Error(data.message || (data.error === "workflow_already_exists" ? "이미 실행한 작업 ID입니다." : data.error) || `HTTP ${response.status}`);
  return data;
}
function error(message) { $("error-banner").textContent = message; $("error-banner").hidden = !message; }
function toast(message) { clearTimeout(toastTimer); $("toast").textContent = message; $("toast").hidden = false; toastTimer = setTimeout(() => $("toast").hidden = true, 2600); }
function time(value) { return new Date(value).toLocaleTimeString("ko-KR", {hour12:false, hour:"2-digit", minute:"2-digit",second:"2-digit"}); }
function workflow() { return snapshot.workflows.find(row => row.global_task_id === selectedRun); }
function isError(event) { return ["failed","input_required","rejected","canceled"].includes(event.status) || event.kind === "delegation_failed" || Number(event.data?.status_code) >= 400; }
function isRequest(event) { return event.kind === "http_request" || event.kind === "kafka_request"; }
function isResponse(event) { return ["http_response","kafka_reply","task_received","task_progress"].includes(event.kind); }
function selectedEvents() { return snapshot.events.filter(event => event.global_task_id === selectedRun); }
function agentName(id) { return names[id] || agents.find(agent => agent.id === id)?.name || id || "Agent"; }
function route(event) { return [event.source,event.target].filter(Boolean).map(agentName).join(" → "); }
function isAgentMessage(event) {
  return ["task_received","delegation_failed","kafka_request","kafka_reply","task_progress"].includes(event.kind) ||
    (["http_request","http_response"].includes(event.kind) && event.data?.method === "POST");
}
function preciseTime(value) { return new Date(value).toLocaleTimeString("ko-KR", {hour12:false, hour:"2-digit", minute:"2-digit", second:"2-digit", fractionalSecondDigits:3}); }
function agentForNode(node, current) {
  return node.assigned_agent_id || current?.request?.agent_id || agents.find(agent => agent.enabled && agent.capabilities.includes(node.capability))?.id;
}
function setFollowLive(value) {
  followLive = value;
  $("follow-live").setAttribute("aria-pressed", String(value));
  $("follow-live").textContent = `실시간 따라가기 ${value ? "ON" : "OFF"}`;
}
function renderNetwork(current) {
  const events = selectedEvents(), nodes = Object.values(current?.state?.tasks || {});
  const active = nodes.find(node => node.status === "working");
  const reply = events.findLast(event => isAgentMessage(event) && isResponse(event));
  const focus = events.find(event => event.id === selectedEvent);
  if (site) renderFlow(current, events, focus);
  const unity = current?.unity;
  $("current-activity").classList.toggle("busy", current?.status === "working");
  $("current-activity").classList.toggle("failed", current?.status === "failed");
  $("activity-agent").textContent = active ? `${agentName(agentForNode(active,current))} 처리 중` : current?.status === "working" && unity ? "Unity 확인·재생 중" : completionLabel(current);
  $("activity-detail").textContent = active ? `${capabilityNames[active.capability] || active.capability} · Agent 응답 대기` : current?.status === "working" && unity ? `${{pending:"명령 승인 대기",accepted:"명령 승인 확인",running:"경로 재생"}[unity.status] || unity.status} · ${Math.round((unity.progress || 0)*100)}%` : current ? `${current.global_task_id} · ${current.status === "completed" ? "처리 종료" : statusLabel[current.status] || current.status}` : "새 작업을 실행해 주세요.";
  if (isPathRun(current)) { $("activity-agent").textContent = pathLabel(current); $("activity-detail").textContent = pathState(current).message || current.global_task_id; }
  $("response-agent").textContent = reply ? route(reply) : "응답 대기";
  $("response-detail").textContent = reply ? `${capabilityNames[reply.capability] || reply.capability || "A2A 메시지"} · ${isError(reply) ? "오류 응답" : statusLabel[reply.status] || "수신 확인"} · ${preciseTime(reply.timestamp)}` : "선택한 작업에서 수신한 Agent 응답이 없습니다.";
  $("latest-response").classList.toggle("received", Boolean(reply));
  $("latest-response").classList.toggle("failed", Boolean(reply && isError(reply)));
  const direction = focus && (isRequest(focus) ? "request" : isResponse(focus) ? "response" : null);
  document.querySelector(".network-panel").dataset.direction = direction || "";
  $("communication-focus").className = `communication-focus ${direction || ""} ${focus && isError(focus) ? "failed" : ""}`;
  $("communication-focus").textContent = focus ? `${followLive ? "실시간 통신" : "선택한 기록"} · ${direction ? title(focus) : `${route(focus)} · ${title(focus)}`} · ${preciseTime(focus.timestamp)}` : "통신 기록을 선택하면 보내는 쪽과 받는 쪽을 강조합니다.";
  for (const id of ["supervisor","cau_process","skku_robot","unist_task"]) {
    const card = $(`agent-${id}`), node = nodes.find(node => agentForNode(node,current) === id);
    const status = id === "supervisor" ? current?.status : node?.status;
    card.classList.remove("working","completed","failed","focus-source","focus-target");
    if (["working","completed","failed"].includes(status)) card.classList.add(status);
    if (status === "canceled") card.classList.add("failed");
    if (direction && focus.source === id) card.classList.add("focus-source");
    if (direction && focus.target === id) card.classList.add("focus-target");
    const ownReply = events.findLast(event => event.source === id && isAgentMessage(event) && isResponse(event));
    card.querySelector(".node-state").textContent = id === "supervisor" ? completionLabel(current) : isPathRun(current) && pathNodeText(id,current) ? pathNodeText(id,current) : status === "working" ? "요청 처리 · 응답 대기" : node?.capability === "process_planning" && current?.state?.artifacts?.process_plan && status === "completed" ? `공정 ${current.state.artifacts.process_plan.operations?.length || 0}개 · 설비 반환` : ownReply ? `${isError(ownReply) ? "오류 응답" : "응답 수신"} · ${time(ownReply.timestamp)}` : statusLabel[status] || (current ? "이번 작업에 참여 안 함" : "작업 대기");
  }
  for (const [edge,id] of [["edge-cau","cau_process"],["edge-skku","skku_robot"],["edge-unist","unist_task"]]) {
    const involved = direction && ((focus.source === id && focus.target === "supervisor") || (focus.target === id && focus.source === "supervisor"));
    const node = nodes.find(node => agentForNode(node,current) === id);
    $(edge).classList.toggle("active", node?.status === "working" && !involved);
    $(edge).classList.toggle("completed", node?.status === "completed");
    $(edge).classList.toggle("focus-request", Boolean(involved && direction === "request"));
    $(edge).classList.toggle("focus-response", Boolean(involved && direction === "response"));
    $(edge).classList.toggle("failed", Boolean(involved && isError(focus)));
  }
}
function title(event) {
  if (event.kind === "http_request" || event.kind === "http_response") {
    const what = event.capability === "gcode_upload" ? "AARB 등록" : (event.data?.url || "").includes("agent-card.json") ? "Agent Card" : "A2A 메시지";
    return `${route(event)} · ${what} ${event.kind === "http_request" ? "요청" : "응답"}`;
  }
  if (event.kind === "kafka_request" || event.kind === "kafka_reply") return `${route(event)} · Kafka ${event.kind === "kafka_request" ? "요청" : "응답"}`;
  if (event.kind === "task_progress") return `${route(event)} · ${phaseText[event.data?.phase] || "접수됨"}${event.data?.phase === "running" ? ` ${Math.round(event.data.progress*100)}%` : ""}`;
  if (event.kind === "task_received") return `${route(event)} · A2A 작업 결과`;
  return labels[event.kind] || event.kind;
}
function summary(event) {
  const route = [names[event.source] || event.source, names[event.target] || event.target].filter(Boolean).join(" → ");
  if (isError(event)) return event.data?.error || event.data?.errors?.[0]?.error || `${route} · ${statusLabel[event.status] || "오류"}`;
  if (event.kind === "http_request" || event.kind === "http_response") {
    let path = event.data?.url || "";
    try { path = new URL(path).pathname; } catch (_) {}
    return `${route} · ${path}`;
  }
  if (event.kind === "kafka_request" || event.kind === "kafka_reply") return `Topic ${event.data?.topic}`;
  if (event.kind === "task_progress") return event.data?.message || route;

  if (event.kind === "workflow_started") return event.data?.goal || "";
  if (event.kind === "artifact_saved") return `${route} · ${event.data?.artifact_type || "artifact"}`;
  if (event.kind === "payload_transformed") return `${event.data?.from_artifact || "process_plan"} → ${event.capability || "robot_path_planning"}`;
  if (event.kind === "workflow_finished") return `${statusLabel[event.status] || event.status} · 결과 ${Object.keys(event.data?.artifacts || {}).length}개`;
  return `${route}${event.capability ? ` · ${event.capability}` : ""}`;
}
function badge(event) {
  if (event.kind === "http_request") return event.data?.method || "SEND";
  if (event.kind === "http_response") return event.data?.status_code || "RECEIVE";
  if (event.kind.startsWith("kafka_")) return "KAFKA";
  if (event.kind === "task_progress") return event.data?.phase || event.data?.state || "PROGRESS";
  if (event.status) return event.status;
  return event.task_node_id || "WORKFLOW";
}

function render() {
  const rows = snapshot.workflows;
  if (!rows.some(row => row.global_task_id === selectedRun)) selectedRun = rows[0]?.global_task_id || null;
  const current = workflow();
  if (followLive) {
    selectedAgent = null;
    const events = selectedEvents();
    selectedEvent = (site && events.findLast(isWireEvent)?.id) || events.findLast(isAgentMessage)?.id || events.at(-1)?.id || null;
  }
  $("stat-runs").textContent = rows.length;
  const completed = rows.filter(row => row.status === "completed").length;
  const finished = rows.filter(row => row.status !== "working").length;
  const working = rows.filter(row => row.status === "working").length;
  $("stat-completed").textContent = completed;
  $("stat-ratio").textContent = finished ? `${Math.round(completed / finished * 100)}%` : "—";
  $("stat-messages").textContent = snapshot.events.filter(event => event.kind === "kafka_request" || isRequest(event) && (event.data?.url || "").includes("message:")).length;
  $("stat-run-note").textContent = working ? `${working}개 작업 진행 중` : rows.length ? "모든 작업 처리됨" : "새로운 작업을 기다리는 중";
  $("history-count").textContent = rows.length;
  $("history").innerHTML = rows.length ? rows.map(row => `<button type="button" class="history-item ${row.global_task_id === selectedRun ? "selected" : ""}" data-run="${escapeHtml(row.global_task_id)}"><span class="status-dot ${escapeHtml(row.status)}"></span><span class="run-text"><strong title="${escapeHtml(row.global_task_id)}">${escapeHtml(row.global_task_id)}</strong><small>${escapeHtml(statusLabel[row.status] || row.status)} · ${time(row.created_at)}</small></span></button>`).join("") : '<div class="history-empty">첫 작업을 실행하면<br>이곳에 기록이 쌓입니다.</div>';
  $("run-select").innerHTML = rows.length ? rows.map(row => `<option value="${escapeHtml(row.global_task_id)}">${escapeHtml(row.global_task_id)} · ${escapeHtml(statusLabel[row.status] || row.status)}</option>`).join("") : '<option value="">작업 없음</option>';
  $("run-select").value = selectedRun || "";
  $("selected-run-label").textContent = current ? `${current.global_task_id} · ${completionLabel(current)}` : "작업을 선택해 주세요";
  $("export").disabled = !current;
  $("launch").disabled = current?.status === "working";
  $("launch").firstElementChild.textContent = current?.status === "working" ? "작업 진행 중…" : "작업 실행";
  renderNetwork(current); renderExecution(current); renderTimeline(); renderDetail();
  $("updated-at").textContent = `마지막 갱신 ${new Date().toLocaleTimeString("ko-KR", {hour12:false})}`;
}

function renderTimeline() {
  // 실행 중 2초마다 오는 진행 상태는 단계마다 마지막 것만 보여 줍니다.
  const events = selectedEvents().filter((event,i,all) => event.kind !== "task_progress" || all[i+1]?.kind !== "task_progress" || all[i+1].data?.phase !== event.data?.phase);
  const visible = events.filter(event => filter === "all" || (filter === "requests" && isRequest(event)) || (filter === "responses" && isResponse(event)) || (filter === "errors" && isError(event)));
  $("event-count").textContent = `${visible.length} events`;
  const pane = $("timeline"), atBottom = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 50;
  if (!visible.length) {
    pane.innerHTML = `<div class="empty-state"><div class="empty-glyph">${filter === "errors" ? "✓" : "⇄"}</div><h3>${filter === "all" ? "첫 번째 통신을 기다립니다" : "해당 기록이 없습니다"}</h3><p>${filter === "all" ? "새 작업을 실행하면 실제 요청과 응답이<br>시간순으로 표시됩니다." : "다른 필터를 선택해 통신 흐름을 확인하세요."}</p></div>`;
    return;
  }
  pane.innerHTML = visible.map(event => `<button type="button" class="event-row ${isError(event) ? "error" : isResponse(event) ? "response" : ""} ${selectedEvent === event.id ? "selected" : ""}" data-event="${event.id}"><span class="event-icon">${isError(event) ? "!" : isRequest(event) ? "↗" : isResponse(event) ? "↙" : event.kind === "workflow_finished" ? "✓" : "·"}</span><span class="event-body"><div><span class="event-title">${escapeHtml(title(event))}</span><span class="event-badge">${escapeHtml(badge(event))}</span></div><div class="event-summary" title="${escapeHtml(summary(event))}">${escapeHtml(summary(event))}</div></span><span class="event-time">${time(event.timestamp)}</span></button>`).join("");
  if (atBottom) pane.scrollTop = pane.scrollHeight;
}

function renderDetail() {
  const current = workflow(), event = snapshot.events.find(item => item.id === selectedEvent);
  document.querySelector('[data-tab="path"]').hidden = !isPathRun(current);
  if (tab === "path" && !isPathRun(current)) return selectTab("payload");
  $("path-view").hidden = tab !== "path"; $("payload").hidden = $("detail-meta").hidden = tab === "path";
  document.querySelector(".inspector-panel .panel-bottom").hidden = tab === "path";
  if (tab === "path") { $("detail-title").textContent = "가공 경로"; $("artifact-picker").hidden = true; $("copy").disabled = true; renderPathView(current); return; }
  let data, meta = "왼쪽 기록이나 에이전트를 선택하세요.", heading = "통신 상세";
  if (tab === "state") { data = current?.state || (current ? {status:current.status,error:current.error} : null); heading = "작업 상태"; meta = current?.global_task_id || "선택한 작업이 없습니다."; }
  else if (tab === "artifacts") {
    const artifacts = current?.state?.artifacts || {};
    if (!artifacts[selectedArtifact]) selectedArtifact = Object.keys(artifacts)[0] || "robot_plan";
    data = artifacts[selectedArtifact] || null; heading = {process_plan:"공정 계획",robot_plan:"로봇 경로 계획",unity_preview:"Unity 재생 결과",machining_conditions:"적용한 공정조건",surface_path:"가공 경로",task_result:"UNIST 실행 결과",error:"중단된 이유"}[selectedArtifact] || selectedArtifact;
    meta = selectedArtifact === "robot_plan" ? "출발·상승·접근·도착 타깃 / 충돌 검사 미실행" : "선택한 작업의 실제 반환 결과";
    $("artifact-picker").innerHTML = Object.keys(artifacts).map(key => `<button type="button" data-artifact="${escapeHtml(key)}" class="${key === selectedArtifact ? "active" : ""}">${escapeHtml(key)}</button>`).join("");
  }
  else if (selectedAgent) { const agent = agents.find(item => item.id === selectedAgent); data = agent?.card || agent; heading = `${names[selectedAgent]} Agent Card`; meta = agent?.error || agent?.url || "연결 상태 확인 중"; }
  else if (event) { data = event.data; heading = title(event); meta = `${summary(event)} · ${time(event.timestamp)}`; }
  $("detail-title").textContent = heading;
  $("artifact-picker").hidden = tab !== "artifacts";
  $("detail-meta").textContent = meta;
  const text = data != null ? JSON.stringify(data, null, 2) : "// 요청, 응답, Agent Card를 여기서 확인할 수 있습니다.";
  $("payload").textContent = text;
  $("copy").disabled = data == null;
  $("payload-size").textContent = data != null ? `${new TextEncoder().encode(text).length.toLocaleString()} bytes` : "—";
}
function chooseRun(id) {
  selectedRun = id; selectedAgent = null;
  setFollowLive(true); selectTab(homeTab(workflow()));
  const events = selectedEvents(); selectedEvent = events.at(-1)?.id || null;
  render();
}
async function refreshSnapshot() {
  // SSE 알림이 몰려도 중복 조회를 한 번으로 합쳐 화면을 갱신합니다.
  if (snapshotBusy) { snapshotAgain = true; return; }
  snapshotBusy = true;
  try {
    const busy = workflow()?.status === "working";
    const previous = snapshot.workflows[0]?.global_task_id;
    snapshot = await api("snapshot");
    const latest = snapshot.workflows[0];
    if (followLive && latest && previous !== latest.global_task_id && selectedRun !== latest.global_task_id) {
      selectedRun = latest.global_task_id;
      tab = homeTab(latest);
    }
    if (busy && workflow()?.status !== "working") refreshAgents(); // 방금 받은 중앙대 답을 고를 수 있게 합니다.
    if (!snapshot.events.some(item => item.id === selectedEvent)) selectedEvent = selectedEvents().at(-1)?.id || null;
    render();
  } catch (exc) { error(`서버 기록을 가져오지 못했습니다. ${exc.message}`); }
  finally { snapshotBusy = false; if (snapshotAgain) { snapshotAgain = false; scheduleSnapshot(); } }
}
function scheduleSnapshot() {
  if (refreshTimer) return;
  refreshTimer = setTimeout(() => { refreshTimer = null; refreshSnapshot(); }, 35);
}
async function refreshAgents() {
  $("refresh").disabled = true;
  try {
    const listing = await api("agents");
    agents = listing.agents;
    if (listing.site && !site) openSite(listing.site);
    if (listing.site) updateSiteMode();
    for (const agent of agents) {
      const card = $(`agent-${agent.id}`); if (!card) continue;
      const badge = card.querySelector(".agent-status"); badge.className = `agent-status ${agent.status}`;
      badge.textContent = {online:"연결됨",offline:"연결 안 됨",disabled:"비활성"}[agent.status] || "확인 중";
      if (site && agent.status === "online" && agent.id !== "supervisor") badge.textContent += ` · ${agent.transport === "kafka" ? "Kafka" : "HTTP"} ${agent.latency_ms} ms`;

      card.querySelector(".agent-endpoint").textContent = agent.url;
      card.querySelector(".agent-endpoint").title = agent.url;
      card.querySelector(".agent-latency").textContent = agent.latency_ms != null ? `${agent.latency_ms} ms` : "—";
      card.title = agent.error || "Agent Card 보기";
    }
    const online = agents.filter(agent => agent.status === "online").length;
    $("stat-agents").textContent = online;
    $("stat-agents").nextElementSibling.textContent = `/ ${agents.length}`;
    $("stat-agent-note").textContent = online === agents.length ? "모든 에이전트에 연결됨" : `${agents.length - online}개 에이전트 연결 확인 필요`;
    updateLaunchOptions(true); render();
  } catch (exc) { error(`에이전트 상태를 확인하지 못했습니다. ${exc.message}`); }
  finally { $("refresh").disabled = false; }
}
function updateSiteMode() {
  const remote = ["cau_process", "unist_task"].every(id =>
    agents.some(row => row.id === id && row.transport === "kafka"));
  const others = agents.filter(row => row.id !== "supervisor"), kafka = remote || others.length > 0 && others.every(row => row.transport === "kafka");
  const local = others.every(row =>
    row.transport === "http" && /^http:\/\/(127\.0\.0\.1|localhost)(:|\/|$)/i.test(row.url));
  const mode = $("site-mode");
  mode.hidden = false;
  mode.textContent = kafka ? "통합 Kafka" : local ? "로컬 HTTP" : "사용자 설정";
  mode.dataset.remote = String(kafka);
  mode.title = kafka ? `중앙대와 ${remote ? "UNIST" : "성균관대"}는 Kafka로 연결합니다. 종료할 때 모든 역할을 Ctrl+C로 닫으세요.`
                      : local ? "모든 기관이 이 PC의 HTTP 주소를 사용합니다." : "기관별 통신 방식을 확인하세요.";
  $("visit-check").hidden = !remote;
}
function openSite(value) {
  // UNIST가 등록된 구성: 세 기관을 나란히 놓고, 쓸 수 있는 실행 방식만 남깁니다.
  site = value;
  $("to-work").hidden = !usesGcode();
  document.body.classList.add("site");
  $("flow").hidden = false;
  $("flow-controls").append($("follow-live"));
  document.querySelector(".topbar").prepend(document.querySelector(".film-banner"));
  document.querySelector(".topbar-right").prepend($("visit-check"));
  document.querySelector(".topbar-right").prepend($("site-mode"));
  if (location.port === "9010" && ["127.0.0.1", "localhost"].includes(location.hostname)
      && !document.getElementById("open-show")) {
    const show = document.createElement("button");
    show.id = "open-show";
    show.className = "secondary-button";
    show.textContent = "Unity 통합 보기";
    show.onclick = () => location.assign("/dashboard/show");
    $("presentation").before(show);
  }
  document.querySelector(".diagram").classList.add("three");
  $("open-settings").textContent = "입력 설정";
  $("edge-unist").hidden = $("agent-unist_task").hidden = false;
  const offered = agents.filter(agent => agent.enabled).flatMap(agent => agent.capabilities), modes = $("workflow-mode");
  for (const [mode, needs] of [[PATH_MODE,["process_planning","surface_path_planning",...(usesGcode() ? [] : ["task_execution"])]],["process_then_robot",["process_planning","robot_path_planning"]]]) {
    const option = modes.querySelector(`[value="${mode}"]`);
    option.hidden = option.disabled = !needs.every(name => offered.includes(name));
  }
  if (!modes.querySelector(`[value="${PATH_MODE}"]`).disabled) { modes.value = PATH_MODE; $("part").value = "specimen_01"; }
  fillPathForm();
  if (followLive) selectTab(homeTab(workflow()));
}
function connectEvents() {
  // 새 이벤트를 받으면 전체 기록을 다시 읽어 작업 상태와 세부 JSON을 맞춥니다.
  stream = new EventSource(`/dashboard/api/events?after=${snapshot.cursor}`);
  stream.onopen = () => { $("live").className = "live"; $("live").innerHTML = "<i></i>LIVE · 실시간 연결"; refreshSnapshot(); };
  stream.onmessage = scheduleSnapshot;
  stream.onerror = () => { $("live").className = "live offline"; $("live").innerHTML = "<i></i>재연결 중"; renderNetwork(workflow()); };
}

$("launch-form").addEventListener("submit", async event => {
  // 사용자 선택을 Supervisor의 WorkflowRequest 형식으로 묶어 제출합니다.
  event.preventDefault(); error("");
  if (!$("launch-form").checkValidity()) { if (!$("launch-settings").open) $("launch-settings").showModal(); $("launch-form").reportValidity(); return; }
  const button = $("launch"); button.disabled = true; button.firstElementChild.textContent = "요청 전송 중…";
  const request = {global_task_id:`TASK-${Date.now()}`, goal:$("goal").value.trim(), part_id:$("part").value.trim()};
  request.workflow_mode = $("workflow-mode").value;
  if (!$("cau-options").hidden) {
    if (!$("cau-priority").hidden && $("cau-objective").value) request.constraints = {objective:$("cau-objective").value};
    if ($("cau-thread").value.trim()) request.thread_id = $("cau-thread").value.trim();
  }
  if (request.workflow_mode === PATH_MODE) {
    request.input = pathInput();
  }
  else {
    request.metadata = {unity_preview:!$("unity-preview").disabled && $("unity-preview").checked};
    if (!$("source").disabled && $("source").value.trim()) request.source = $("source").value.trim();
    if (!$("destination").disabled && $("destination").value.trim()) request.requested_machine_id = $("destination").value.trim();
  }
  try {
    if (request.workflow_mode === "direct") {
      request.capability = $("capability").value;
      if ($("target-agent").value) request.agent_id = $("target-agent").value;
      request.input = JSON.parse($("capability-input").value || "{}");
      if (!request.input || Array.isArray(request.input) || typeof request.input !== "object") throw new Error("추가 입력은 JSON 객체여야 합니다.");
    }
    const response = await api("workflows", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(request)});
    selectedRun = response.global_task_id; selectedEvent = null; selectedAgent = null; setFollowLive(true); tab = request.workflow_mode === PATH_MODE ? "path" : "payload";
    $("launch-settings").close();
    toast("작업을 접수했습니다. 통신 기록이 실시간으로 갱신됩니다.");
    await refreshSnapshot(); selectTab(tab);
  } catch (exc) { error(`작업을 시작하지 못했습니다. ${exc.message}`); }
  finally { button.disabled = workflow()?.status === "working"; button.firstElementChild.textContent = button.disabled ? "작업 진행 중…" : "작업 실행"; }
});
function updateLaunchOptions(loadAgents = false) {
  // 선택한 Agent가 제공하는 기능만 보여주고, Unity 옵션은 경로 작업에서만 엽니다.
  const direct = $("workflow-mode").value === "direct", surface = $("workflow-mode").value === PATH_MODE;
  $("path-input").hidden = $("path-input").disabled = !surface;
  if (loadAgents) {
    const previous = $("target-agent").value;
    $("target-agent").innerHTML = '<option value="">기능으로 자동 선택</option>' + agents.filter(agent => agent.id !== "supervisor" && agent.enabled).map(agent => `<option value="${escapeHtml(agent.id)}">${escapeHtml(names[agent.id] || agent.name)}</option>`).join("");
    $("target-agent").value = [...$("target-agent").options].some(option => option.value === previous) ? previous : "";
  }
  const previousCapability = $("capability").value;
  const available = [...new Set(agents.filter(agent => agent.id !== "supervisor" && agent.enabled && (!$("target-agent").value || agent.id === $("target-agent").value)).flatMap(agent => agent.capabilities))];
  if (available.length) {
    $("capability").innerHTML = available.map(capability => `<option value="${escapeHtml(capability)}">${escapeHtml(capabilityNames[capability] || capability)}</option>`).join("");
    $("capability").value = available.includes(previousCapability) ? previousCapability : available.includes("robot_path_planning") ? "robot_path_planning" : available[0];
  }
  const capability = $("capability").value;
  const demo = agents.find(agent => agent.id === "cau_process")?.health?.backend === "demo";
  const directDemo = demo && direct && ["process_planning","process_information","equipment_selection"].includes(capability);
  $("cau-options").hidden = !(directDemo || (demo && surface));
  $("cau-priority").hidden = directDemo && capability !== "process_planning";
  $("robot-input").hidden = $("preview-field").hidden = surface || directDemo;
  for (const id of ["direct-agent-field","direct-capability-field","direct-input"]) $(id).hidden = !direct;
  const robot = !surface && (!direct || capability === "robot_path_planning");
  $("unity-preview").disabled = !robot;
  $("unity-preview").checked = robot && previewWanted;
  $("source").disabled = !robot; $("source").required = direct && robot;
  $("destination").disabled = surface || directDemo || direct && !["robot_path_planning","process_planning"].includes(capability);
  $("destination").required = direct && robot;
  $("part").required = !direct || ["robot_path_planning","process_planning","equipment_selection"].includes(capability);
  const goal = defaultGoals[direct ? capability : $("workflow-mode").value] || `선택한 ${capability} 기능을 실행합니다.`;
  if (Object.values(defaultGoals).includes($("goal").value)) $("goal").value = goal;
  $("launch-note").textContent = directDemo ? "중앙대 규칙 기반 데모 · 합성 데이터로 답하며 로봇을 실행하지 않습니다." :
    surface && usesGcode() ? "G-code를 만들기만 합니다. 올리기와 실행은 사람이 정합니다." : surface ? "UNIST에서 작업을 승인한 뒤 경로를 실행합니다." : direct ? "선택한 Agent의 기능을 실행합니다." : "중앙대 공정 계획을 받은 뒤 성균관대 로봇 경로를 요청합니다.";
  if (!workflow()) renderExecution(null);
}
$("workflow-mode").addEventListener("change", () => updateLaunchOptions());
$("target-agent").addEventListener("change", () => { $("capability-input").value = "{}"; updateLaunchOptions(); });
$("capability").addEventListener("change", () => { $("capability-input").value = "{}"; updateLaunchOptions(); });
$("unity-preview").addEventListener("change", () => { previewWanted = $("unity-preview").checked; });
updateLaunchOptions();
$("history").addEventListener("click", event => { const button = event.target.closest("[data-run]"); if (button) chooseRun(button.dataset.run); });
$("run-select").addEventListener("change", event => chooseRun(event.target.value));
for (const list of [$("timeline"), $("flow-history")]) list.addEventListener("click", event => {
  const button = event.target.closest("[data-event]");
  if (!button) return;
  setFollowLive(false); selectedEvent = Number(button.dataset.event); selectedAgent = null;
  selectTab("payload"); render();
});
document.querySelectorAll("[data-agent]").forEach(button => button.addEventListener("click", () => { setFollowLive(false); selectedAgent = button.dataset.agent; selectedEvent = null; selectTab("payload"); render(); }));
document.querySelectorAll("[data-filter]").forEach(button => button.addEventListener("click", () => { filter = button.dataset.filter; document.querySelectorAll("[data-filter]").forEach(item => item.classList.toggle("active", item === button)); renderTimeline(); }));
function selectTab(value) { tab = value; document.querySelectorAll("[data-tab]").forEach(button => { const active = button.dataset.tab === value; button.classList.toggle("active", active); button.setAttribute("aria-selected", String(active)); }); renderDetail(); }
document.querySelectorAll("[data-tab]").forEach(button => button.addEventListener("click", () => { setFollowLive(false); selectTab(button.dataset.tab); }));
$("artifact-picker").addEventListener("click", event => { const button = event.target.closest("[data-artifact]"); if (button) { selectedArtifact = button.dataset.artifact; renderDetail(); $("payload").scrollTop = 0; } });
$("show-cau-plan").addEventListener("click", () => {
  setFollowLive(false); selectedAgent = null; selectedArtifact = "process_plan";
  selectedEvent = selectedEvents().findLast(event => event.kind === "task_received" && event.capability === "process_planning")?.id || null;
  selectTab("artifacts"); render(); $("payload").scrollTop = 0;
});
$("follow-live").addEventListener("click", () => {
  setFollowLive(!followLive);
  if (followLive) {
    if (site && snapshot.workflows[0]) selectedRun = snapshot.workflows[0].global_task_id;
    selectTab(homeTab(workflow()));
  }
  render();
});
$("cancel-run").addEventListener("click", async () => {
  try { await api(`workflows/${encodeURIComponent(selectedRun)}/cancel`, {method:"POST"}); toast("중지를 요청했습니다. 상대 기관의 확인을 기다립니다."); await refreshSnapshot(); }
  catch (exc) { error(`중지하지 못했습니다. ${exc.message}`); }
});
new ResizeObserver(() => { if (tab === "path") renderPathView(workflow()); }).observe($("path-plot"));
$("open-settings").addEventListener("click", () => $("launch-settings").showModal());
$("close-settings").addEventListener("click", () => $("launch-settings").close());
$("presentation").addEventListener("click", () => { document.body.classList.toggle("presentation"); $("presentation").textContent = document.body.classList.contains("presentation") ? "기본 보기" : "촬영 보기"; render(); });
$("visit-close").onclick = () => $("visit-status").close();
$("visit-check").onclick = async () => {
  const button = $("visit-check"), message = $("visit-message"), results = $("visit-results"), save = $("visit-download");
  button.disabled = save.disabled = true;
  message.textContent = "토픽과 두 기관의 응답을 확인하고 있습니다.";
  results.replaceChildren();
  $("visit-status").showModal();
  const row = (name, detail, ok) => {
    const item = document.createElement("div"), key = document.createElement("strong"), text = document.createElement("span");
    key.textContent = name; text.textContent = detail;
    item.className = ok ? "pass" : "review";
    item.append(key, text); results.append(item);
  };
  try {
    const report = await api("preflight", {method:"POST"});
    message.textContent = time(report.checked_at) + " 점검 결과 · 작업 요청 없이 상태만 조회했습니다.";
    for (const t of report.topics || []) {
      row(t.name, t.ready ? t.partitions.map(p => "파티션 " + p.partition + "  /  리더 " + p.leader + "  /  ISR " + p.isr.join(", ")).join(" · ") : "토픽 또는 복제 상태 확인 필요", t.ready);
    }
    if (!report.topics_ready) row("토픽 확인 필요", "서버 주소, 토픽과 리더 상태를 확인하세요.", false);
    if (!Object.values(report.settings).every(Boolean)) row("설정 확인 필요", "두 기관 Kafka, 중앙대 demo, UNIST TCP 모의 전용", false);
    if (report.error) row("조회 오류", report.error, false);
    for (const id of ["cau_process", "unist_task"]) {
      const a = report.agents?.[id];
      row(names[id], !a ? "미검사" : a.online ? `응답 수신 · ${a.latency_ms} ms` : "응답 없음", a?.online);
    }
    const u = report.agents?.unist_task;
    if (u?.online) {
      row("UNIST 실행기", (u.executor === "fake_unity" ? "TCP 모의 실행기" : u.executor === "unity" ? "Unity" : "연결 안 됨") + " · " + (u.instances ?? "—") + "개", u.unity_ready);
      row("대기 상태", "대기점 " + (u.pending ?? "—") + "개 · " + (u.rpm ?? "—") + " rpm", u.idle);
    }
    row("Unity 촬영 전 연결", report.unity_ready ? "연결 및 대기 상태 확인" : "미확인 · 실행기와 설정을 점검하세요.", report.unity_ready);
    save.onclick = () => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
      a.download = "preflight-" + report.checked_at.replace(/[^0-9]/g, "") + ".json";
      a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    };
    save.disabled = false;
  } catch (exc) { message.textContent = "점검이 끝나지 않았습니다. " + exc.message; }
  finally { button.disabled = false; }
};
$("presentation").textContent = "촬영 보기";
if (new URLSearchParams(location.search).get("presentation") === "1") { document.body.classList.add("presentation"); $("presentation").textContent = "기본 보기"; }
$("refresh").addEventListener("click", async () => { error(""); await Promise.all([refreshSnapshot(),refreshAgents()]); });
$("copy").addEventListener("click", async () => { try { await navigator.clipboard.writeText($("payload").textContent); toast("JSON을 복사했습니다."); } catch (_) { toast("복사 권한을 확인하거나 JSON을 직접 선택해 복사해 주세요."); } });
$("export").addEventListener("click", () => {
  const current = workflow(); if (!current) return;
  const blob = new Blob([JSON.stringify({workflow:current,events:selectedEvents()},null,2)], {type:"application/json"});
  const url = URL.createObjectURL(blob), link = document.createElement("a");
  link.href = url; link.download = `${current.global_task_id.replace(/[^a-zA-Z0-9_-]/g,"_")}-a2a-trace.json`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
});
window.addEventListener("beforeunload", () => stream?.close());
(async () => { await refreshSnapshot(); connectEvents(); refreshAgents(); setInterval(refreshAgents, 20000); setInterval(refreshSnapshot, 2500); })();
