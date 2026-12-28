"use strict";

// Client는 한 대화에 여러 작업을 만듭니다. 대시보드에서 직접 시작한 작업은 각각 따로 표시합니다.
function chatGroups(rows, turns) {
  const groups = new Map();
  for (const row of rows) {
    const turn = Object.hasOwn(turns, row.global_task_id) ? turns[row.global_task_id] : null;
    const key = turn ? "client:" + row.request.thread_id : "run:" + row.global_task_id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push({row, turn});
  }
  for (const group of groups.values()) group.reverse();
  return groups;
}

function chatReplies(row, turn) {
  if (turn) {
    const waiting = turn.status === "working";
    const progress = waiting && snapshot.events.findLast(e => e.global_task_id === row.global_task_id && e.kind === "task_progress");
    return [{
      agent: row.request.agent_id, at: waiting ? null : row.updated_at,
      status: row.status === "canceled" ? "canceled" : turn.status,
      text: turn.answer || phaseText[progress?.data?.phase] || "응답을 기다리고 있습니다.",
      metrics: turn.metrics,
    }];
  }

  // 직접 실행은 전송 중간 상태를 반복하지 않고 기관별 최종 응답을 요약합니다.
  const events = selectedEvents();
  const replies = events.filter(e => e.kind === "task_received" && e.status === "completed").map(e => {
    const result = e.data?.artifacts?.[0]?.data;
    let text = describeTransfer(e, events).payload;
    if (e.capability === "process_planning") {
      const message = result?.cau_report?.messages?.findLast(m => m.role !== "user" && typeof m.content === "string");
      text = message?.content || result?.operations?.[0]?.description || text;
    }
    if (e.capability === "task_execution" && result?.stop_confirmed !== false) {
      text = result?.message || (isPathRun(row) && row.status === "completed" ? pathLabel(row) : text);
    }
    return {agent: e.source, at: e.timestamp, status: e.status, text};
  });
  if (row.status === "working") {
    const [owner, action] = currentOwner(row, events);
    replies.push({agent: "supervisor", status: "working", text: owner + " · " + action});
  } else if (row.status !== "completed" || !replies.length) {
    replies.push({agent: "supervisor", at: row.updated_at, status: row.status,
      text: row.state?.errors?.at(-1)?.error || row.error || completionLabel(row)});
  }
  return replies;
}

function chatElement(tag, css, text) {
  const node = document.createElement(tag);
  node.className = css;
  if (text != null) node.textContent = text;
  return node;
}

function chatTime(value) {
  const stamp = chatElement("time", "", time(value).slice(0, 5));
  stamp.dateTime = value;
  stamp.title = new Date(value).toLocaleString("ko-KR");
  return stamp;
}

function chatReply({agent, at, status, text, metrics}) {
  const reply = chatElement("div", "chat-reply");
  const name = agentName(agent);
  const initials = {cau_process:"C", skku_robot:"S", unist_task:"U", supervisor:"A"};
  const avatar = chatElement("span", "chat-avatar", initials[agent] || "A");
  avatar.dataset.role = agent;
  avatar.setAttribute("aria-hidden", "true");
  const body = chatElement("div", "chat-content");
  const byline = chatElement("div", "chat-byline");
  byline.append(chatElement("strong", "", name));
  if (at) byline.append(chatTime(at));
  const bubble = chatElement("div", "chat-bubble");
  if (status === "working") {
    bubble.append(chatElement("span", "chat-wait"));
  } else if (status !== "completed") {
    reply.classList.add("chat-error");
    byline.append(chatElement("strong", "", statusLabel[status] || "확인 필요"));
  }
  bubble.append(document.createTextNode(text));
  if (metrics?.length) {
    const values = chatElement("div", "chat-metrics");
    for (const metric of metrics) values.append(chatElement("span", "", metric));
    bubble.append(values);
  }
  body.append(byline, bubble);
  reply.append(avatar, body);
  return reply;
}

function chatEntry(row, turn) {
  const entry = chatElement("article", "chat-entry");
  entry.dataset.task = row.global_task_id;
  const title = turn ? turn.step + "단계 · " + turn.title : "작업 실행";
  const marker = chatElement("button", "chat-step", title);
  marker.type = "button";
  marker.title = title + " 통신 기록 보기";
  const user = chatElement("div", "chat-user");
  user.setAttribute("aria-label", "사용자");
  user.append(chatTime(row.created_at), chatElement("p", "chat-bubble", row.request.goal));
  entry.append(marker, user, chatElement("div", "chat-answers"));
  return entry;
}

function setupChat() {
  const panel = $("chat-panel"), toggle = $("chat-toggle"), log = $("chat-log"), picker = $("chat-select");
  const wide = matchMedia("(min-width: 1280px)");
  let currentKey, selectedTask, optionsKey;

  function nearEnd() {
    return log.scrollHeight - log.clientHeight - log.scrollTop < 32;
  }
  function updateJump() {
    $("chat-latest").hidden = log.hidden || nearEnd();
    $("chat-hint").hidden = !followLive || !$("chat-latest").hidden;
  }
  function jumpToEnd() {
    log.scrollTop = log.scrollHeight;
    updateJump();
  }
  log.addEventListener("scroll", updateJump);
  new ResizeObserver(() => {
    if (panel.open && $("chat-latest").hidden) jumpToEnd();
    else updateJump();
  }).observe(log);
  $("chat-latest").onclick = jumpToEnd;

  function showPanel(visible) {
    if (panel.open) panel.close();
    if (visible) {
      if (wide.matches) panel.open = true;
      else panel.showModal();
      const active = log.querySelector('.chat-step[aria-pressed="true"]')?.parentElement;
      if (active && active !== log.lastElementChild) {
        log.scrollTop = active.offsetTop - 10;
        updateJump();
      } else jumpToEnd();
    }
    toggle.setAttribute("aria-expanded", String(visible));
  }
  panel.addEventListener("close", () => toggle.setAttribute("aria-expanded", String(panel.open)));
  toggle.onclick = () => showPanel(!panel.open);
  $("chat-close").onclick = () => { showPanel(false); toggle.focus(); };
  wide.onchange = () => showPanel(wide.matches);
  showPanel(wide.matches);

  picker.onchange = () => chooseRun(picker.value, false);
  log.onclick = event => {
    const step = event.target.closest(".chat-step");
    if (!step) return;
    chooseRun(step.parentElement.dataset.task, false);
    if (!wide.matches) panel.close();
  };
  $("chat-resume").onclick = () => {
    chooseRun(snapshot.workflows[0].global_task_id);
    jumpToEnd();
  };

  return function renderChat(current) {
    $("chat-empty").hidden = !!current;
    $("chat-picker").hidden = log.hidden = $("chat-foot").hidden = !current;
    $("chat-resume").hidden = followLive;
    if (!current) {
      $("chat-count").textContent = "";
      log.replaceChildren();
      picker.replaceChildren();
      currentKey = selectedTask = optionsKey = null;
      updateJump();
      return;
    }

    const groups = chatGroups(snapshot.workflows, snapshot.client_turns || {});
    const options = [], atEnd = nearEnd();
    let selected;
    for (const [key, group] of groups) {
      const first = group[0].row, latest = group.at(-1).row;
      const label = time(first.created_at) + "  ·  " + first.request.goal.replace(/\s+/g, " ").slice(0, 60);
      options.push([label, latest.global_task_id]);
      if (group.some(item => item.row === current)) selected = {key, group};
    }
    const signature = JSON.stringify(options);
    if (signature !== optionsKey) {
      picker.replaceChildren(...options.map(([label, id]) => new Option(label, id)));
      optionsKey = signature;
    }
    const {key, group} = selected;
    picker.value = group.at(-1).row.global_task_id;
    picker.title = group[0].row.request.goal;
    $("chat-count").textContent = group[0].turn ? "요청 " + group.length + "건" : "작업 요약";
    $("chat-hint").textContent = group[0].turn ? "단계를 선택하면 통신 기록을 볼 수 있습니다." : "기관별 응답을 요약한 내용입니다.";

    // 정기 갱신 중 읽던 위치와 키보드 초점을 보존합니다.
    const changed = currentKey !== key;
    if (changed || log.firstElementChild?.dataset.task !== group[0].row.global_task_id) log.replaceChildren();
    let active;
    group.forEach(({row, turn}, i) => {
      const entry = log.children[i] || chatEntry(row, turn);
      if (!entry.parentNode) log.append(entry);
      const answers = entry.lastElementChild, replies = chatReplies(row, turn);
      const version = JSON.stringify(replies);
      if (answers.version !== version) {
        answers.replaceChildren(...replies.map(chatReply));
        answers.version = version;
      }
      entry.firstElementChild.setAttribute("aria-pressed", String(row === current));
      if (row === current) active = entry;
    });
    if (selectedTask !== current.global_task_id && current !== group.at(-1).row) {
      log.scrollTop = active.offsetTop - 10;
    } else if (changed || atEnd) {
      jumpToEnd();
    }
    currentKey = key;
    selectedTask = current.global_task_id;
    updateJump();
  };
}
