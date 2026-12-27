"use strict";
// Supervisor가 관측한 전송과 작업 담당은 서로 다릅니다. 진행 보고가 와도 실행 담당은 바뀌지 않습니다.
function isWireEvent(e) {
  if (e.kind === "http_response") {
    if (e.data?.final_poll === true) return true;
    // 접수는 task_progress로 표시하고 마지막 조회 응답에 담긴 정지 결과를 남깁니다.
    const state = e.data?.body?.task?.status?.state;
    if (["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"].includes(state)) return false;
  }
  return ["kafka_request", "kafka_reply", "task_progress"].includes(e.kind) ||
    (["http_request", "http_response"].includes(e.kind) && e.data?.method === "POST");
}

function describeTransfer(e, events) {
  const data = e.data || {}, body = data.body || {};
  const task = body.task || body.result?.task || body.result || (data.final_poll ? body : {});
  const input = (task.message || body.message)?.parts?.find(p => p.data)?.data || {};
  const artifact = (task.artifacts || data.artifacts)?.[0];
  const output = artifact?.parts?.find(p => p.data)?.data || artifact?.data;
  const request = isRequest(e), progress = e.kind === "task_progress";
  const related = events.findLast(row => row.id <= e.id && row.task_node_id === e.task_node_id &&
    isRequest(row) && isWireEvent(row));
  const isKafka = e.kind.startsWith("kafka_") || (progress && (data.topic || related?.kind === "kafka_request"));
  const url = data.url || related?.data?.url || "";
  const channel = isKafka ? "Kafka" : /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:|\/|$)/i.test(url) ? "로컬 HTTP" : url ? "HTTP" : "A2A";
  const topic = isKafka ? data.topic || related?.data?.body?.reply_topic : "";
  const state = task.status?.state?.replace("TASK_STATE_","").toLowerCase() || e.status;
  const failed = isError(e) || ["failed", "rejected", "canceled", "input_required"].includes(state);
  const kind = failed ? "오류" : request ? "요청" : progress ? data.phase ? "진행 보고" : "접수 상태" : "응답";
  const capability = capabilityNames[e.capability] || e.capability || "작업";
  let payload = capability, brief;
  if (failed) payload = output?.message || data.error || statusLabel[state] || "처리 실패";
  else if (progress) {
    const pct = data.phase === "running" ? " " + digits(100 * data.progress) + "%" : "";
    payload = (phaseText[data.phase] || data.message || statusLabel[data.state] || "요청 접수") + pct;
    if (data.phase === "running" && data.tcp_command?.segment) payload += " · 진입 포함 " + data.tcp_command.segment + "/" + data.tcp_command.segments + "구간";
  } else if (request) {
    const arg = input.input || input;
    if (e.capability === "surface_path_planning") {
      payload = "경로 계산 · 이송 " + digits(arg.feed_rate_mm_min) + " mm/min · 줄 간격 " + digits(arg.step_over_mm, 2) + " mm";
      brief = "경로 계산 · 줄 간격 " + digits(arg.step_over_mm, 2) + " mm";
    } else if (e.capability === "task_execution") {
      payload = (arg.execution_mode === "unity_simulation" ? "트윈 실행" : "실행 요청") + " · 경로점 " + digits(arg.targets?.length) + "개 · " + digits(arg.spindle_speed_rpm) + " rpm";
      brief = "실행 요청 · 경로점 " + digits(arg.targets?.length) + "개";
    } else {
      payload = input.constraints?.goal || input.goal || capability + " 요청";
      if (e.capability === "process_planning") brief = [input.material, "공정조건 요청"].filter(Boolean).join(" · ");
    }
  } else if (output?.cau_report?.metadata?.selected) {
    const report = output.cau_report, id = report.metadata.selected;
    const row = report.table?.rows?.find(v => v.candidate === id);
    payload = "후보 " + id + " 추천" + (row ? " · 이송 " + digits(row.feed_rate_mm_min) + " mm/min · " + digits(row.spindle_speed_rpm) + " rpm" : "");
    brief = "후보 " + id + (row ? " · " + digits(row.feed_rate_mm_min) + " mm/min" : " 추천");
  } else if (artifact?.name === "surface_path" && output) {
    payload = digits(output.pass_count) + "줄 · 경로점 " + digits(output.targets?.length) + "개 · " + digits(output.path_length_mm, 1) + " mm";
  } else if (artifact?.name === "task_result" && output) {
    payload = output.stop_confirmed === false ? "정지 미확인 · 현장 확인 필요" : output.stop_confirmed ?
      "정지 확인 · 대기점 " + digits(output.pending_after_stop) + "개 · " + digits(output.rpm_after_stop) + " rpm" : output.message || "실행 결과";
  } else payload = capability + " " + (statusLabel[state] || "응답");
  return {channel, topic, kind, payload, brief:brief || payload, failed};
}

function currentOwner(current, events) {
  if (!current) return ["작업 대기", "작업을 실행하면 실제 송수신 기록이 여기에 표시됩니다."];
  if (current.status !== "working") return [current.status === "completed" ? "Supervisor" : "작업 종료", completionLabel(current)];
  if (events.some(e => e.kind === "cancel_requested")) return ["Supervisor", "중지 요청 · 종료 확인 대기"];
  const node = Object.values(current.state?.tasks || {}).find(t => t.status === "working");
  if (current.unity && !node) return ["Unity", completionLabel(current)];
  if (!node) return ["Supervisor", events.some(isWireEvent) ? "응답 처리 및 작업 조정" : "요청 접수"];
  const who = agentName(agentForNode(node,current));
  const last = events.findLast(e => e.task_node_id === node.task_node_id && isWireEvent(e));
  if (last && ["kafka_reply","http_response"].includes(last.kind)) return ["Supervisor", who + " 응답 확인"];
  if (node.capability !== "task_execution") return [who, (capabilityNames[node.capability] || node.capability) + " 응답 대기"];
  const report = last?.kind === "task_progress" && last.data;
  if (report?.phase === "waiting_approval") return ["UNIST 작업자", "원점과 경로 확인 · 실행 승인 대기"];
  if (report?.phase === "running") {
    const actor = report.executor === "fake_unity" ? "TCP 모의 실행기" :
      current.request?.input?.execution_mode === "machine_dry_run" ? "UNIST" : report.executor === "unity" ? "Unity 트윈" : who;
    return [actor, "경로 실행 중  " + digits(100 * report.progress) + "%"];
  }
  return [who, phaseText[report?.phase] || "실행 요청 접수 대기"];
}

function renderFlow(current, events, focus) {
  const offline = $("live").classList.contains("offline");
  const ongoing = current?.status === "working";
  const [owner, action] = currentOwner(current, events);
  const pinned = !followLive && Boolean(focus);
  const last = events.findLast(isWireEvent);
  const event = pinned ? focus : last;
  const past = current && current !== snapshot.workflows[0];
  $("flow-label").textContent = offline ? "마지막 확인" : past ? "선택한 작업" : !current || ongoing ? "현재 담당" : "처리 결과";
  $("flow-owner").textContent = owner;
  $("flow-action").textContent = action;
  $("flow-run").textContent = current?.global_task_id || "";
  $("flow").dataset.state = offline ? "offline" : current && !ongoing && current.status !== "completed" ? "error" : ongoing ? "working" : "idle";
  $("flow-exchange").hidden = !event || !isWireEvent(event);
  if (!$("flow-exchange").hidden) {
    const m = describeTransfer(event, events);
    $("flow-from").textContent = agentName(event.source);
    $("flow-to").textContent = agentName(event.target);
    $("flow-channel").textContent = m.channel;
    $("flow-kind").textContent = (pinned ? "선택한 기록" : "최근 통신") + " · " + m.kind;
    $("flow-topic").textContent = m.topic || "";
    $("flow-time").textContent = preciseTime(event.timestamp);
    $("flow-payload").textContent = $("flow-payload").title = m.payload;
    $("flow-exchange").dataset.kind = m.failed ? "error" : isRequest(event) ? "request" : "response";
    if ($("flow-exchange").dataset.event !== String(event.id) && !offline && !pinned && ongoing &&
        !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      $("flow-exchange").querySelector("i").animate([{transform:"scaleX(.72)"},{transform:"scaleX(1)"}],{duration:380});
    }
    $("flow-exchange").dataset.event = event.id;
  }
  // 본문은 실제 수신한 진행 메시지에 포함된 TCP 성공 응답만 사용합니다.
  const cmd = event?.kind === "task_progress" && event.data?.tcp_command;
  $("flow-command").hidden = !cmd || !pinned && !ongoing;
  if (!$("flow-command").hidden) {
    const device = event.data.executor === "fake_unity" ? "TCP 모의 실행기" : "Unity 트윈";
    const detail = cmd.op === "move" ? "이동 목표 (" + (cmd.target_mm || []).map(n => digits(n, 2)).join(", ") +
      ") mm · 이송 " + digits(cmd.feed_mm_min) + " mm/min" :
      cmd.op === "evaluate" ? "도달 검사 통과 · 최소 관절 여유 " + digits(cmd.margin_deg,2) + "°" :
      "주축 " + digits(cmd.rpm) + " rpm";
    $("flow-command").textContent = "UNIST → " + device + "   TCP / JSON     " + detail + "  ·  응답 확인";
  }
  const history = events.filter(e => isWireEvent(e) && e.kind !== "task_progress");
  $("flow-history").hidden = !history.length;
  // 여러 송수신이 한 번의 SSE 갱신에 들어와도 모두 남깁니다. 선택한 버튼과 키보드 초점을 유지합니다.
  const key = JSON.stringify([selectedRun, ...history.map(e => e.id)]);
  if ($("flow-history").dataset.key !== key) {
    $("flow-history").dataset.key = key;
    $("flow-history").replaceChildren(...history.map(e => {
      const m = describeTransfer(e, events), button = document.createElement("button");
      button.type = "button";
      button.dataset.event = e.id;
      button.className = m.failed ? "error" : isRequest(e) ? "request" : "response";
      const who = document.createElement("strong"), what = document.createElement("span");
      who.textContent = route(e);
      what.textContent = m.brief;
      button.title = [preciseTime(e.timestamp),m.channel,m.topic,route(e),m.payload].filter(Boolean).join(" · ");
      button.append(who,what);
      return button;
    }));
  }
  for (const button of $("flow-history").children)
    button.setAttribute("aria-pressed", String(Number(button.dataset.event) === event?.id));
}
