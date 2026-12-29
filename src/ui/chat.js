"use strict";

// Client는 한 대화에 여러 작업을 만듭니다. 대시보드에서 직접 시작한 작업은 각각 따로 표시합니다.
function chatGroups(rows, turns, work = {}) {
  const groups = new Map();
  for (const row of rows) {
    const turn = Object.hasOwn(turns, row.global_task_id) ? turns[row.global_task_id] : null;
    const action = Object.hasOwn(work, row.global_task_id) ? work[row.global_task_id] : null;
    const key = action ? "work:" + action.session : turn ? "client:" + row.request.thread_id : "run:" + row.global_task_id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(action ? {row, turn, action} : {row, turn});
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
      text: turn.answer || phaseText[progress?.data?.phase] || (waiting ? "" : "응답 내용이 없습니다."),
      metrics: turn.metrics,
    }];
  }

  // 직접 실행 한 건에 여러 기관이 참여할 수 있으므로 각 기관에 맡긴 요청과 답을 순서대로 표시합니다.
  const events = snapshot.events.filter(e => e.global_task_id === row.global_task_id);
  const replies = [];
  for (const e of events) {
    if (e.kind === "delegation_started" && !row.request.agent_id) {
      replies.push(chatRequest(e.target, describeTransfer(e, events).payload));
    }
    if (e.kind !== "task_received" || e.status !== "completed") continue;
    const result = e.data?.artifacts?.[0]?.data;
    let text = describeTransfer(e, events).payload;
    if (e.capability === "process_planning") {
      const message = result?.cau_report?.messages?.findLast(m => m.role !== "user" && typeof m.content === "string");
      text = message?.content || result?.operations?.[0]?.description || text;
    }
    if (e.capability === "task_execution" && result?.stop_confirmed !== false) {
      text = result?.message || (isPathRun(row) && row.status === "completed" ? pathLabel(row) : text);
    }
    if (e.capability === "slot_milling") text = result?.message || text;
    replies.push({agent: e.source, at: e.timestamp, status: e.status, text, by:result?.by});
  }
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

const agencies = {cau_process:"CAU", skku_robot:"SKKU", unist_task:"UNIST"};
const chatName = id => ({cau_process:"중앙대학교", skku_robot:"성균관대학교"})[id] || agentName(id);
const chatRequest = (to, text) => ({agent:"supervisor", to, text, status:"completed"});

function talkCard(agent) {
  const card = chatElement("section", "talk");
  card.dataset.agent = agent;
  card.ariaLabel = "Supervisor와 " + chatName(agent) + "의 대화";
  return card;
}
function cauDialogue(request, reply, turn) {
  const card = talkCard("cau_process"), agency = chatElement("div", "from-agency");
  agency.append(reply);
  card.append(request, agency);
  const nodes = [card];
  if (turn?.relay) nodes.push(chatReply({agent:"supervisor", text:turn.relay, by:"전달", status:"completed"}));
  if (turn?.question) nodes.push(chatReply({agent:"supervisor", text:turn.question, status:"completed"}));
  return nodes;
}

// 사용자에게 보내는 Supervisor 말풍선에만 적용합니다. 원문과 기관 간 메시지는 그대로 둡니다.
function supervisorChatText(text) {
  const lines = [];
  let fence = "";
  for (const raw of text.split(/\r?\n/)) {
    let line = raw.trim();
    // 코드 블록은 바깥 표식만 빼고 G-code 본문과 들여쓰기를 보존합니다.
    if (fence) {
      if (line === fence) fence = "";
      else lines.push(raw);
      continue;
    }
    const opening = /^(`{3,}|~{3,})\s*[\w.+#-]*$/.exec(line);
    if (opening) {
      fence = opening[1];
      continue;
    }
    line = line.replace(/^(?:>\s+)+(?![\s\d.+-])/, "").replace(/^#{1,6}\s+/, "");
    if (!line || /^(?:-{3,}|\*{3,}|_{3,})$/.test(line)) continue;
    if (line.startsWith("|") && line.endsWith("|")) {
      const cells = line.slice(1, -1).split("|").map(cell => cell.trim());
      if (cells.length > 1) {
        if (cells.every(cell => /^:?-+:?$/.test(cell))) continue;
        line = cells.join(" · ");
      }
    }
    // 음수, 소수점, 치수의 곱셈 기호, 파일명 안의 밑줄은 서식으로 해석하지 않습니다.
    lines.push(line
      .replace(/^(?:[-+*]|\d+[.)])\s+/, "")
      .replace(/\*\*(.+?)\*\*/g, "$1")
      .replace(/(^|[\s("'“‘])(__|_|\*)(?=\S)(.+?)(?<!\s)\2(?!\w)/g, "$1$3")
      .replace(/(`+)(.+?)\1/g, "$2")
      .replace(/!?\[([^\]]+)\]\(([^)]+)\)/g, "$1 ($2)"));
  }
  return lines.join("\n") || text;
}

function chatReply({agent, to, at, status, text, metrics, by}) {
  const reply = chatElement("div", "chat-reply");
  const avatar = chatElement("img", "chat-avatar");
  avatar.src = ($("agent-" + agent) || $("agent-supervisor")).querySelector("img").src;
  avatar.dataset.role = agent;
  avatar.alt = "";
  avatar.title = chatName(agent);
  const body = chatElement("div", "chat-content");
  const byline = chatElement("div", "chat-byline");
  byline.append(chatElement("strong", "", chatName(agent)));
  if (at) byline.append(chatTime(at));
  const bubble = chatElement("div", by === "LLM" ? "chat-bubble by-llm" : "chat-bubble");
  bubble.title = {LLM:"LLM이 쓴 말입니다.", 규칙:"프로그램이 정해진 문장으로 알립니다.", 계산:"프로그램이 계산 결과로 만든 문장입니다."}[by] || "";
  const waiting = status === "working";
  if (agent === "supervisor" && to) {
    const name = chatName(to), code = agencies[to];
    const target = chatElement("div", "chat-target");
    target.append(chatElement("strong", "", "호출 에이전트:"), " " + (code && code !== name ? name + " (" + code + ")" : name));
    const prompt = chatElement("div", "chat-prompt");
    prompt.append(chatElement("strong", "", "요청사항:"), " " + text);
    bubble.title = "Supervisor 요청";
    bubble.classList.add("chat-request");
    bubble.append(target, prompt);
  } else if (waiting && !text?.trim() && !metrics?.length) {
    const wait = chatElement("span", "chat-wait");
    wait.append(...Array.from({length:3}, () => document.createElement("i")));
    wait.setAttribute("role", "status");
    wait.ariaLabel = wait.title = chatName(agent) + " 응답 대기 중";
    bubble.append(wait);
  } else {
    const message = text || "";
    bubble.textContent = agent === "supervisor" && status === "completed" ? supervisorChatText(message) : message;
  }
  if (!waiting && status !== "completed") {
    reply.classList.add("chat-error");
    byline.append(chatElement("strong", "", statusLabel[status] || "확인 필요"));
  }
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
  const wide = matchMedia("(min-width: 960px)");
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
      // 모바일에서 대화가 닫힌 동안에는 말풍선의 실제 높이를 측정할 수 없습니다.
      const conversation = $("conversation");
      conversation.scrollTop = conversation.scrollHeight;
    }
    toggle.setAttribute("aria-expanded", String(visible));
  }
  panel.addEventListener("close", () => toggle.setAttribute("aria-expanded", String(panel.open)));
  toggle.onclick = () => showPanel(!panel.open);
  $("chat-close").onclick = () => { showPanel(false); toggle.focus(); };
  wide.onchange = () => showPanel(wide.matches);
  showPanel(wide.matches);

  picker.onchange = () => { document.dispatchEvent(new Event("workspace:trace")); chooseRun(picker.value, false); };
  log.onclick = event => {
    const step = event.target.closest(".chat-step");
    if (!step) return;
    document.dispatchEvent(new Event("workspace:trace"));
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

    const groups = chatGroups(snapshot.workflows, snapshot.client_turns || {}, snapshot.work_turns || {});
    const options = [], atEnd = nearEnd();
    let selected;
    for (const [key, group] of groups) {
      const first = group[0].row, latest = group.at(-1).row;
      const label = time(first.created_at) + "  ·  " + (group[0].action?.text || first.request.goal).replace(/\s+/g, " ").slice(0, 60);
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
    $("chat-count").textContent = group[0].action ? "자율 작업실 · 기관 호출 " + group.length + "건" : group[0].turn ? "요청 " + group.length + "건" : "작업 요약";
    $("chat-hint").textContent = group[0].action ? "기관을 선택하면 통신 기록을 볼 수 있습니다." : group[0].turn ? "단계를 선택하면 통신 기록을 볼 수 있습니다." : "기관별 응답을 요약한 내용입니다.";

    // 정기 갱신 중 읽던 위치와 키보드 초점을 보존합니다.
    const changed = currentKey !== key;
    if (changed || log.firstElementChild?.dataset.task !== group[0].row.global_task_id) log.replaceChildren();
    let active;
    group.forEach(({row, turn, action}, i) => {
      const entry = log.children[i] || chatEntry(row, turn);
      if (action) {
        entry.firstElementChild.textContent = "지시 " + action.number + " · " + agentName(row.request.agent_id);
        entry.querySelector(".chat-user p").textContent = action.text;
        entry.querySelector(".chat-user").hidden = group[i - 1]?.action?.number === action.number;
      }
      if (!entry.parentNode) log.append(entry);
      const answers = entry.lastElementChild, replies = chatReplies(row, turn);
      const prompt = row.request.capability === "slot_milling" && row.request.input?.message || row.request.goal;
      if (row.request.agent_id && prompt) replies.unshift(chatRequest(row.request.agent_id, prompt));
      const conversation = turn || action;
      const version = JSON.stringify([replies, conversation?.relay, conversation?.question]);
      if (answers.version !== version) {
        const nodes = replies.map(chatReply);
        if (conversation && replies[0]?.to === "cau_process" && replies[1]?.agent === "cau_process") {
          nodes.splice(0, 2, ...cauDialogue(nodes[0], nodes[1], conversation));
        }
        answers.replaceChildren(...nodes);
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
