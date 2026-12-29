"use strict";

// 서버에서 선택한 대화 방식으로 현재 탭의 세션을 복원합니다.
(() => {
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
const agencies = {cau_process:"CAU", skku_robot:"SKKU", unist_task:"UNIST"};
const prompts = [
  "AL6061 가공 조건을 추천해 줘", "표면 거칠기 Ra 0.7 µm 이하로 조정해 줘",
  "최종 공정 조건을 선정해 줘", "줄 간격 5 mm로 경로를 계산해 줘", "간격을 3 mm로 변경해 줘", "최종 경로를 트윈에서 실행해 줘",
];
const draft = $("draft"), privacy = $("helper").textContent;
const auto = () => document.body.dataset.supervisorMode === "autonomous";
let session, timer, recognition, plan, submitting = false, cancelling = false, offline = false;
const storageKey = () => auto() ? "twinverse.work.session" : "twinverse.client.session";
const root = () => auto() ? "/dashboard/api/work" : "/client/api/sessions";
const endpoint = () => root() + "/" + session.id;
const get = key => { try { return sessionStorage.getItem(key); } catch { return null; } };
const keep = (key, value) => { try { sessionStorage.setItem(key, value); } catch {} };
const element = chatElement;
const gallery = createMachiningView(api, alertUser, refresh);
let lastMessages = "";
async function api(path, body) {
  const options = {cache: "no-store", signal: AbortSignal.timeout(12000)};
  if (body) Object.assign(options, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.message || "요청을 처리하지 못했습니다.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function alertUser(message = "") {
  $("alert").textContent = message;
  $("alert").hidden = !message;
}


function plot(points) {
  const ns = "http://www.w3.org/2000/svg";
  const graph = document.createElementNS(ns, "svg");
  graph.setAttribute("class", "plot");
  graph.setAttribute("role", "img");
  graph.setAttribute("aria-label", "계산된 경로의 XY 평면 미리보기");
  const xs = points.map(p => p[0]), ys = points.map(p => -p[1]);
  const x = Math.min(...xs), y = Math.min(...ys);
  const width = Math.max(.1, Math.max(...xs) - x), height = Math.max(.1, Math.max(...ys) - y);
  const m = Math.max(width, height) * .06;
  graph.setAttribute("viewBox", [x-m, y-m, width+2*m, height+2*m].join(" "));
  const line = document.createElementNS(ns, "polyline");
  line.setAttribute("points", xs.map((value, i) => [value, ys[i]].join(",")).join(" "));
  graph.append(line);
  return graph;
}


function controls() {
  const current = auto() ? null : session?.stages?.[session.completed];
  const busy = !!session?.busy, listening = !!recognition;
  const locked = !session || busy || submitting || offline || (!auto() && (!session.configured || !current));
  draft.disabled = locked;
  draft.readOnly = listening;
  $("send").disabled = locked || listening || !draft.value.trim();
  $("send").hidden = busy;
  $("send").querySelector("span").textContent = auto() ? "전송" :
    current?.agent === "unist_task" ? "시뮬레이션 요청" : current ? agencies[current.agent] + "에 보내기" : "보내기";
  $("cancel").hidden = !busy;
  $("cancel").disabled = cancelling || offline;
  $("cancel").textContent = cancelling ? "취소 확인 중" : "요청 취소";
  $("mic").disabled = !Recognition || locked;
  $("mic").setAttribute("aria-pressed",String(listening));
  $("mic").querySelector("span").textContent = listening ? "인식 종료" : "음성 입력";
  $("listen").textContent = listening ? "듣는 중…" : "";
  $("new").disabled = submitting || busy || listening;
  $("another").disabled = submitting;
  $("path-fields").disabled = locked || listening || $("path-fields").hidden;
  document.querySelectorAll(".examples button, .retry").forEach(button => button.disabled = locked || listening);
}

function history(show) {
  $("current-chat").hidden = show;
  $("chat-history").hidden = !show;
  $("new").hidden = show;
  document.querySelectorAll("[data-chat]").forEach(b => b.hidden = (b.dataset.chat === "history") === show);
  if (show) {
    gallery.view("events");
    $("chat-log").scrollTop = $("chat-log").scrollHeight;
  } else $("conversation").scrollTop = $("conversation").scrollHeight;
}
document.querySelectorAll("[data-chat]").forEach(b => b.onclick = () => history(b.dataset.chat === "history"));
$("direct-open").onclick = () => {
  $("utilities").hidePopover();
  const panel = document.querySelector(".launch-panel");
  panel.hidden = !panel.hidden;
  $("direct-open").ariaExpanded = String(!panel.hidden);
  if (!panel.hidden) { gallery.view("events"); panel.scrollIntoView({block:"nearest"}); }
};
function showTrace(id) {
  gallery.view("events");
  if (!$("chat-panel").matches(":modal")) document.querySelector(".section-heading").scrollIntoView({block:"nearest"});
  else $("chat-panel").close();
  if (snapshot.workflows.some(row => row.global_task_id === id)) chooseRun(id, false);
  else toast("이 요청의 기록을 아직 불러오지 못했습니다.");
}
function marker(text, id) {
  const b = element("button","chat-step",text);
  b.type = "button";
  b.title = "통신 기록 보기";
  b.onclick = () => showTrace(id);
  return b;
}
function userText(text) {
  const node = element("div", "chat-user");
  node.append(element("p", "chat-bubble", text));
  return node;
}
function showTurn(turn) {
  const group = element("article","chat-entry");
  group.dataset.task = turn.task_id;
  group.append(marker(turn.step + "단계 · " + session.stages[turn.step-1].title,turn.task_id),userText(turn.text));
  const reply = chatReply({agent:turn.agent, status:turn.status, text:turn.answer || "응답을 기다리고 있습니다.",metrics:turn.metrics});
  if (turn.points?.length) reply.querySelector(".chat-bubble").append(plot(turn.points));
  if (turn.status === "failed") {
    const retry = element("button","retry","입력 다시 사용");
    retry.onclick = () => fill(turn.text);
    reply.querySelector(".chat-content").append(retry);
  }
  group.append(reply);
  return group;
}
function workLine(line) {
  if (line.who === "user") return userText(line.text);
  if (line.who === "note") return element("p","work-note",line.text);
  if (line.title === "검토" && line.order) {
    // LLM이 남긴 검토 기록은 누구에게 하는 말이 아니므로 말풍선으로 보이지 않습니다.
    const good = line.state === "done", check = element("p", "work-check" + (good ? "" : " again"),
      good ? "✓ " + (line.picture ? "3D 그림과 수치로" : "수치로") + " 결과를 확인했습니다" : "↻ 결과가 지시와 달라 다시 맡깁니다");
    check.title = line.text;
    return check;
  }
  const who = line.agent || "supervisor";
  const node = element("div", who === "supervisor" ? "work-line" : "work-line from-agency");
  const completed = {cau_process:"가공 조건을 확인했어요.", skku_robot:"슬롯 경로와 G-code를 생성했어요."};
  const caption = line.state === "working" ? "" : line.state === "failed" ? "요청 실패" :
    line.state === "refused" ? "조건 확인 필요" : line.title === "검토" ? "검토 완료" : completed[who] || "완료";
  const metrics = (line.values || []).map(([k,v]) => k+" "+v);
  if (line.title === "검토" && line.state === "done" && line.text && !line.order) metrics.unshift("검토 완료");
  const status = line.state === "working" ? "working" : ["failed","refused"].includes(line.state) ? "failed" : "completed";
  const reply = chatReply({agent:who, status, text:line.text || caption, metrics:line.file ? ["📎 " + line.file] : metrics, by:line.by});
  if (line.task_id) {
    const trace = marker("", line.task_id);
    trace.classList.add("chat-trace");
    trace.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 7h13l-3-3M17 13H4l3 3"/></svg>';
    trace.title = trace.ariaLabel = line.title + " · " + line.via + " 통신 기록 보기";
    reply.append(trace);
  }
  node.append(reply);
  return node;
}
// 규칙 검토의 수치와 바로 이어지는 최종 답변은 같은 말풍선에서 보여 줍니다.
// 모델이 남긴 별도 검토 의견이나 거절 사유는 원문 그대로 보존합니다.
function workMessages(rows) {
  const messages = [];
  for (const line of rows) {
    const check = messages.at(-1);
    if (line.who === "supervisor" && check?.title === "검토" && check.state === "done" &&
        !check.text && check.by === line.by && !check.task_id) {
      messages[messages.length - 1] = {...check, text:line.text};
    } else messages.push(line);
  }
  // Supervisor와 한 기관이 주고받은 말은 이어지는 동안 카드 하나에 모읍니다. 사용자에게 하는 말은 카드 밖에 둡니다.
  const nodes = [];
  let partner, card;
  messages.forEach((line, i) => {
    const node = workLine(line);
    node.dataset.row = i;
    const other = line.title === "검토" && line.order ? partner : line.who === "supervisor" ? line.to :
      line.agent !== "supervisor" && !line.needs_input && line.agent;
    if (other && other !== partner) {
      card = element("section", "talk");
      card.ariaLabel = "Supervisor와 " + chatName(other) + "의 대화";
      nodes.push(card);
    }
    partner = other;
    if (other) card.append(node);
    else nodes.push(node);
  });
  return nodes;
}
function messages(rows) {
  const signature = JSON.stringify(rows);
  if (signature === lastMessages) return;
  const before = lastMessages ? JSON.parse(lastMessages) : [];
  lastMessages = signature;
  const box = $("conversation"), atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 45;
  $("messages").replaceChildren(...(auto() ? workMessages(rows) : rows.map(showTurn)));
  // 새로 온 말과, 기다리던 답으로 바뀐 말풍선만 떠오르게 합니다.
  for (const node of $("messages").querySelectorAll("[data-row]")) {
    const i = node.dataset.row;
    node.classList.toggle("fresh", !before[i] || before[i].state === "working" && rows[i]?.state !== "working");
  }
  $("welcome").hidden = rows.length > 0;
  if (atEnd || rows.length < 3) box.scrollTop = box.scrollHeight;
}
function render(data) {
  const before = session;
  session = data;
  if (!data.busy) cancelling = false;
  const isWork = auto(), stage = data.stages?.[data.completed];
  $("steps").hidden = isWork;
  $("finished").hidden = isWork || !!stage;
  $("composer").hidden = !$("finished").hidden;
  $("path-fields").hidden = stage?.agent !== "skku_robot";
  $("session-head").hidden = isWork;
  if (!isWork) {
    $("stage").textContent = stage ? stage.title + " · " + agencies[stage.agent] : "시나리오 완료";
    $("count").textContent = data.completed + " / 6";
  }
  if (isWork) {
    if (!data.plan_id) plan = null;
    else if (data.plan) plan = data.plan;
    gallery.update(data,plan);
  } else {
    $("steps").replaceChildren(...data.stages.map(({agent, title},i) => {
      const node = element("li",i < data.completed ? "done" : i === data.completed ? "active" : "");
      node.title = (i+1) + ". " + title;
      node.setAttribute("aria-label",node.title);
      node.append(element("span","",i < data.completed ? "✓" : i+1),element("small","",agencies[agent]));
      return node;
    }));
    if (!before || before.completed !== data.completed) {
      $("spacing").value = data.options.step_over_mm;
      $("height").value = data.options.approach_height_mm;
    }
    if (!data.configured) alertUser("6단계 대화에는 CAU와 UNIST가 필요합니다. 서버의 연결 설정을 확인하세요.");
  }
  $("welcome-title").textContent = isWork ? "어떤 슬롯을 만들까요?" : "어떤 공정이 필요한가요?";
  $("welcome-intro").textContent = isWork ? (data.has_cau ? "공정 조건을 확인하고 SKKU에서 슬롯 경로를 계산합니다." : "로컬 SKKU에 사용할 공구 지름, 회전수, 이송속도를 함께 입력하세요.") : "한 번 전송할 때 한 단계씩 진행합니다.";
  const suggestions = isWork ? data.has_cau ? ["판재에 깊이 0.1 mm로 슬롯을 만들고 싶어요", "2 mm 엔드밀로 깊이 0.1 mm 슬롯 4개 만들어 줘"] :
    ["6 mm 엔드밀, 슬롯 3개, 깊이 1 mm, 6000 rpm, 이송 480 mm/min"] : [prompts[0],"표면 거칠기 Ra 0.7 µm 이하로 해 줘"];
  $("examples").replaceChildren(...suggestions.map(text => {
    const b = element("button","",text); b.type = "button"; b.onclick = () => fill(text); return b;
  }));
  const rows = data.lines || data.turns;
  const last = rows.at(-1);
  draft.placeholder = last?.needs_input ? (last.who === "supervisor" ? "Supervisor 질문에 답해 주세요" : "중앙대 질문에 답해 주세요") :
    isWork ? "메시지를 입력하세요" : prompts[data.completed] || "";
  $("helper").textContent = (isWork && data.model ? "대화와 3D 그림이 " + data.model + " 모델에 전송됩니다. " : "") +
    (!Recognition ? "이 브라우저에서는 텍스트로 입력하세요." : stage?.agent === "unist_task" ? "작업자 승인 후 Unity에서만 실행합니다." : privacy);
  // Supervisor가 생각하는 동안에는 Supervisor의 말풍선에서 기다립니다.
  const shown = isWork ? inTurn(rows) : rows;
  const thinking = isWork && data.busy && shown.at(-1)?.state !== "working";
  messages(thinking ? [...shown, {who:"supervisor", state:"working"}] : shown);
  controls();
}

// 성균관대는 바로 계산해 부탁과 답이 한 번에 도착합니다. 그럴 때는 부탁을 먼저 보이고 답은 잠시 뒤에 보입니다.
// 보이는 순서만 나눌 뿐 작업은 기다리지 않습니다.
const PAUSE = 900;
let seen = 0, hold = 0;
function inTurn(rows) {
  const asked = rows.findIndex((line, i) => i >= seen && line.who === "supervisor" && line.to && rows[i + 1] && rows[i + 1].state !== "working");
  if (asked >= 0 && !hold) {
    hold = Date.now() + PAUSE;
    setTimeout(() => session && render(session), PAUSE + 20);
  }
  if (asked >= 0 && Date.now() < hold) return [...rows.slice(0, asked + 1), {...rows[asked + 1], state:"working", text:"", values:[]}];
  hold = 0;
  seen = rows.length;
  return rows;
}

function schedule(delay=520) {
  clearTimeout(timer);
  timer = setTimeout(refresh, delay);
}
async function refresh() {
  const sid = session?.id;
  if (!sid) return;
  try {
    const data = await api(endpoint() + (auto() && plan ? "?have=" + encodeURIComponent(plan.plan_id) : ""));
    if (session?.id !== sid) return;
    if (offline) alertUser();
    if (data.revision > session.revision) draft.value = "";
    offline = false;
    render(data);
    if (data.busy) schedule();
    else scheduleSnapshot();
  } catch (error) {
    if (session?.id !== sid) return;
    offline = true;
    if (error.status === 404) {
      session.busy = false;
      alertUser(error.message + " 새 대화를 시작하세요.");
    } else {
      alertUser("상태를 다시 확인합니다. 요청은 자동 재전송하지 않습니다.");
      schedule(2500);
    }
    controls();
  }
}
async function openSession(reset=false) {
  clearTimeout(timer);
  submitting = true;
  session = plan = null;
  lastMessages = "";
  offline = false;
  history(false);
  gallery.mode(auto());
  if (reset) draft.value = "";
  controls();
  alertUser();
  try {
    const id = reset ? null : get(storageKey());
    let data;
    if (id) {
      try { data = await api(root() + "/" + encodeURIComponent(id)); }
      catch (error) { if (error.status !== 404) throw error; }
    }
    data ||= await api(root(), {});
    keep(storageKey(),data.id);
    hold = 0;
    seen = data.lines?.length || 0;  // 이미 나눈 대화는 바로 모두 보입니다.
    render(data);
    if (data.busy) schedule();
    $("conversation").scrollTop = $("conversation").scrollHeight;
  } catch (error) {
    alertUser("대화를 열지 못했습니다. " + error.message + " 새 대화로 다시 시도하세요.");
  } finally {
    submitting = false;
    controls();
  }
}
$("composer").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("send").disabled || session.busy) return;
  const message = {text:draft.value.trim(), revision:session.revision};
  if (!$("path-fields").hidden) {
    message.step_over_mm = $("spacing").valueAsNumber;
    message.approach_height_mm = $("height").valueAsNumber;
  }
  submitting = true;
  controls();
  alertUser();
  try {
    setFollowLive(true);
    const data = await api(endpoint() + (auto() ? "/say" : ""),message);
    draft.value = "";
    if (auto()) {
      gallery.view("preview");
      session.busy = true;
      await refresh();
    } else {
      render(data);
      schedule();
    }
    $("conversation").scrollTop = $("conversation").scrollHeight;
    scheduleSnapshot();
  } catch (error) {
    alertUser(error.message);
    if (![403,422,429].includes(error.status)) await refresh();
  } finally { submitting = false; controls(); }
});
$("cancel").onclick = async () => {
  if (!session?.busy || cancelling) return;
  cancelling = true;
  controls();
  try {
    await api(auto() ? endpoint() + "/cancel" : "/dashboard/api/workflows/" + session.turns.at(-1).task_id + "/cancel", {});
    schedule(120);
  } catch (error) {
    cancelling = false;
    if (error.status !== 404) alertUser(error.message);
    controls();
  }
};
function onInput() {
  // 경로 계산기는 수치 입력을 사용합니다. 해석한 값은 보내기 전에 사용자가 고칠 수 있습니다.
  if (!$("path-fields").hidden) {
    const spacing = draft.value.match(/간격(?:은|을|이)?\s*[:=]?\s*(\d+(?:\.\d+)?)\s*(?:mm|밀리(?:미터)?)/i);
    const height = draft.value.match(/접근\s*높이(?:는|를|가)?\s*[:=]?\s*(\d+(?:\.\d+)?)\s*(?:mm|밀리(?:미터)?)/i);
    if (spacing) $("spacing").value = spacing[1];
    if (height) $("height").value = height[1];
  }
  controls();
}
function fill(text) {
  draft.value = text;
  onInput();
  draft.focus();
}
draft.addEventListener("input", onInput);
draft.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (!recognition && !$("send").disabled) $("composer").requestSubmit();
  }
});


$("mic").onclick = () => {
  if (recognition) {
    recognition.stop();
    return;
  }
  if (!Recognition) return;
  alertUser();
  const prefix = draft.value.trimEnd();
  const engine = new Recognition();
  recognition = engine;
  engine.lang = "ko-KR";
  engine.continuous = false;
  engine.interimResults = true;
  engine.onresult = event => {
    if (recognition !== engine) return;
    const speech = Array.from(event.results, result => result[0].transcript).join(" ").trim();
    const text = [prefix, speech].filter(Boolean).join(" ");
    draft.value = text.slice(0, draft.maxLength);
    if (text.length > draft.maxLength) alertUser("2,000자까지만 입력할 수 있습니다. 인식된 내용을 확인하세요.");
    onInput();
  };
  function end() {
    if (recognition !== engine) return;
    recognition = null;
    controls();
    draft.focus();
  }
  engine.onerror = event => {
    if (recognition !== engine) return;
    const errors = {
      "not-allowed": "마이크 권한을 허용하거나 텍스트를 입력하세요.",
      "service-not-allowed": "브라우저에서 음성 인식이 차단되었습니다. 텍스트를 입력하세요.",
      "audio-capture": "연결된 마이크를 확인하세요.",
      "no-speech": "음성을 듣지 못했습니다. 다시 말해 주세요.",
      network: "음성 인식 서비스에 연결할 수 없습니다. 텍스트를 입력하세요.",
    };
    alertUser(errors[event.error] || "음성 인식을 마치지 못했습니다. 텍스트로 계속 입력할 수 있습니다.");
    end();
  };
  engine.onend = end;
  controls();
  try { engine.start(); } catch { end(); alertUser("마이크를 시작하지 못했습니다. 브라우저 권한을 확인하세요."); }
};


$("new").onclick = () => {
  if (!session || !session.revision && !draft.value) openSession(true);
  else { $("restart").returnValue = ""; $("restart").showModal(); }
};
$("restart").onclose = () => { if ($("restart").returnValue === "reset") openSession(true); };
$("another").onclick = () => openSession(true);
window.addEventListener("pagehide", () => recognition?.abort());
window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
openSession();
})();
