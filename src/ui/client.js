"use strict";
const $ = id => document.getElementById(id);
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
const names = {cau_process: "CAU", skku_robot: "SKKU", unist_task: "UNIST"};
const agencies = {cau_process: "중앙대", skku_robot: "성균관대", unist_task: "UNIST"};
const hints = [
  "가공할 소재와 원하는 조건을 입력하세요",
  "조정하고 싶은 조건을 입력하세요",
  "경로 계산에 사용할 최종 조건을 요청하세요",
  "경로 계산을 요청하세요. 예) 줄 간격 5 mm로 계산해 줘",
  "최종 경로를 요청하세요. 예) 간격을 3 mm로 바꿔 줘",
  "최종 경로의 Unity 시뮬레이션 요청을 입력하세요",
];
const base = "/client/api/sessions";
const key = "twinverse.client.session";
const draft = $("draft");
const privacy = $("helper").textContent;
let session, recognition, timer, submitting = false, cancelling = false, offline = false;

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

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

function controls() {
  const current = session?.stages[session.completed];
  const busy = !!session?.busy;
  const locked = !current || busy || submitting || offline || !session.configured;
  const listening = !!recognition;
  draft.disabled = locked;
  draft.readOnly = listening;
  $("send").disabled = locked || listening || !draft.value.trim();
  $("send").hidden = !current || busy;
  $("send").querySelector("span").textContent = current?.agent === "unist_task" ? "시뮬레이션 요청" :
    current ? names[current.agent] + "에 보내기" : "보내기";
  $("cancel").hidden = !busy;
  $("cancel").disabled = cancelling || offline;
  $("cancel").textContent = cancelling ? "취소 확인 중" : "요청 취소";
  $("mic").disabled = !Recognition || locked;
  $("mic").setAttribute("aria-pressed", String(listening));
  $("mic").querySelector("span").textContent = listening ? "인식 종료" : "음성 입력";
  $("listen").textContent = listening ? "듣고 있습니다…" : "";
  $("new").disabled = busy || submitting || listening;
  $("another").disabled = submitting;
  $("path-fields").disabled = locked || listening || $("path-fields").hidden;
  document.querySelectorAll(".examples button, .retry").forEach(button => button.disabled = locked || listening);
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

function showTurn(turn) {
  const entry = element("article", "entry");
  const row = element("div", "agent"), response = element("div", "response");
  const title = element("div", "agent-info");
  title.append(element("strong", "", agencies[turn.agent]), element("span", "", turn.step + "단계 · " + session.stages[turn.step-1].title));
  const waiting = turn.agent === "unist_task" ? "작업자 승인 및 시뮬레이션 결과를 기다리고 있습니다." : "응답을 기다리고 있습니다.";
  const answer = element("div", "reply " + turn.status, turn.answer || waiting);
  if (turn.points?.length) answer.append(plot(turn.points));
  if (turn.metrics?.length) {
    const group = element("div", "metrics");
    turn.metrics.forEach(text => group.append(element("span", "", text)));
    answer.append(group);
  }
  response.append(title, answer);
  if (turn.status === "failed" && turn === session.turns.at(-1)) {
    const retry = element("button", "retry", "입력 다시 불러오기");
    retry.onclick = () => fill(turn.text);
    response.append(retry);
  }
  row.append(element("span", "avatar " + turn.agent, names[turn.agent][0]), response);
  entry.append(element("div", "you", turn.text), row);
  return entry;
}

function render(data) {
  session = data;
  const {stages, completed, turns, busy} = data;
  const current = stages[completed];
  if (!busy) cancelling = false;
  $("count").textContent = completed + " / " + stages.length;
  $("progress").style.width = (completed / stages.length * 100) + "%";
  $("stage").textContent = current ? (completed+1) + "단계 · " + names[current.agent] + (busy ? " 처리 중" : "") : "모든 단계 완료";
  $("steps").replaceChildren(...stages.map(({agent, title}, i) => {
    const item = element("li", i < completed ? "done" : i === completed ? "active" : "");
    if (i === completed) item.setAttribute("aria-current", "step");
    const number = element("span", "number", String(i+1));
    if (i < completed) {
      number.innerHTML = '<svg aria-label="완료"><use href="#check"/></svg>';
    }
    const label = element("div", "");
    label.append(element("small", "", names[agent]), element("strong", "", title));
    item.append(number, label);
    return item;
  }));
  $("welcome").hidden = turns.length > 0;
  $("messages").replaceChildren(...turns.map(showTurn));
  $("composer").hidden = !current;
  $("finished").hidden = !!current;
  $("path-fields").hidden = current?.agent !== "skku_robot";
  $("spacing").value = data.options.step_over_mm;
  $("height").value = data.options.approach_height_mm;
  draft.placeholder = busy ? "응답을 받은 뒤 다음 요청을 보낼 수 있습니다." : hints[completed] || "";
  $("helper").textContent = !current ? "작업별 요청과 응답은 통신 대시보드에서 확인할 수 있습니다." :
    !Recognition ? "이 브라우저는 음성 인식을 지원하지 않습니다. 텍스트로 입력해 주세요." :
    current.agent === "unist_task" ? "작업자가 승인한 뒤 Unity에서만 실행합니다. 음성은 브라우저의 인식 서비스에서 처리될 수 있습니다." : privacy;
  if (!data.configured) alertUser("세 기관이 등록된 설정이 필요합니다. 메인 PC에서 .\\demo.cmd aws main 으로 시작하세요.");
  controls();
  $("conversation").scrollTop = turns.length ? $("conversation").scrollHeight : 0;
}

function remember(id) {
  try { sessionStorage.setItem(key, id); } catch { /* 저장 제한 시 현재 화면에서만 대화를 유지합니다. */ }
}

async function openSession(id = "") {
  clearTimeout(timer);
  submitting = true;
  controls();
  try {
    const data = await api(id ? base + "/" + id : base, id ? undefined : {});
    remember(data.id);
    offline = false;
    draft.value = "";
    alertUser();
    render(data);
    if (data.busy) schedule();
  } catch (error) {
    if (error.status === 404 && id) return await openSession();
    alertUser("대화를 열지 못했습니다. Supervisor 연결을 확인하고 새 대화를 눌러 주세요.");
  } finally {
    submitting = false;
    controls();
  }
}

function schedule(delay = 700) {
  clearTimeout(timer);
  timer = setTimeout(refresh, delay);
}

async function refresh() {
  const id = session.id;
  try {
    const data = await api(base + "/" + id);
    if (session.id !== id) return;
    if (offline) alertUser();
    const changed = data.revision !== session.revision || data.busy !== session.busy;
    offline = false;
    if (changed) {
      if (data.revision !== session.revision) draft.value = "";
      render(data);
    } else controls();
    if (data.busy) schedule();
  } catch (error) {
    if (session.id !== id) return;
    offline = true;
    if (error.status === 404) {
      session.busy = false;
      alertUser(error.message);
    } else {
      alertUser("상태를 다시 확인하고 있습니다. 요청은 자동으로 재전송하지 않습니다.");
      schedule(2500);
    }
    controls();
  }
}

$("composer").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("send").disabled || session.busy) return;
  const message = {text: draft.value.trim(), revision: session.revision};
  if (!$("path-fields").hidden) {
    message.step_over_mm = $("spacing").valueAsNumber;
    message.approach_height_mm = $("height").valueAsNumber;
  }
  submitting = true;
  controls();
  alertUser();
  try {
    const data = await api(base + "/" + session.id, message);
    draft.value = "";
    render(data);
    schedule();
  } catch (error) {
    if ([403, 422, 429].includes(error.status)) alertUser(error.message);
    else {
      offline = true;
      alertUser("전송 상태를 확인하고 있습니다.");
      await refresh();
    }
  } finally {
    submitting = false;
    controls();
  }
});

$("cancel").onclick = async () => {
  if (!session?.busy || cancelling) return;
  cancelling = true;
  controls();
  const id = session.turns.at(-1).task_id;
  try {
    await api("/dashboard/api/workflows/" + id + "/cancel", {});
  } catch (error) {
    if (session.turns.at(-1)?.task_id !== id || !session.busy) return;
    cancelling = false;
    if (error.status !== 404) alertUser("취소 요청을 확인하지 못했습니다. 작업 상태를 확인해 주세요.");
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
document.querySelectorAll(".examples button").forEach(button => button.onclick = () => fill(button.textContent));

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
  if (!session || (!session.turns.length && !draft.value) || session.completed === session.stages.length) openSession();
  else { $("restart").returnValue = ""; $("restart").showModal(); }
};
$("restart").onclose = () => { if ($("restart").returnValue === "reset") openSession(); };
$("another").onclick = () => openSession();
function rail(visible) {
  $("rail").classList.toggle("open", visible);
  $("show-rail").setAttribute("aria-expanded", String(visible));
  $("shade").hidden = !visible;
  document.querySelector("main").inert = visible;
  $(visible ? "hide-rail" : "show-rail").focus();
}
$("show-rail").onclick = () => rail(true);
$("hide-rail").onclick = $("shade").onclick = () => rail(false);
document.addEventListener("keydown", event => { if (event.key === "Escape" && !$("shade").hidden) rail(false); });
matchMedia("(max-width:880px)").onchange = () => { if (!$("shade").hidden) rail(false); };
window.addEventListener("pagehide", () => recognition?.abort());
let saved;
try { saved = sessionStorage.getItem(key); } catch { /* 세션 저장이 차단된 브라우저 */ }
openSession(saved || "");
