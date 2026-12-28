// Supervisor와 나눈 대화, 기관별 진행 상태, 가공 조건, G-code를 보여 줍니다. 3D 그림은 scene.js가 그립니다.
import { MillingScene } from "./scene.js";

const ICONS = {
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.6-6.5 8-6.5s8 2.5 8 6.5"/>',
  supervisor: '<path d="M12 3l2 6 6 2-6 2-2 6-2-6-6-2 6-2z"/><path d="M19.5 16.500v4M17.500 18.500h4"/>',
  cau_process: '<path d="M4 6h8M18 6h2M4 12h2M12 12h8M4 18h9M19 18h1"/><circle cx="15" cy="6" r="2.500"/><circle cx="9" cy="12" r="2.500"/><circle cx="16" cy="18" r="2.500"/>',
  skku_robot: '<circle cx="6" cy="19" r="2.500"/><circle cx="18" cy="5" r="2.500"/><path d="M8.500 19H16a3.500 3.500 0 0 0 0-7H8a3.500 3.500 0 0 1 0-7h7.500"/>',
  unist_task: '<path d="M5 21h9M9.500 21v-5M9.500 16L6 9.500 14 5l4.500 4"/><circle cx="6" cy="9.500" r="1.800"/><circle cx="14" cy="5" r="1.800"/><path d="M18.500 9l-2 3M18.500 9l2.500 2.500"/>',
  practice: '<path d="M9 3h6M10 3v6L4.800 18.300A1.800 1.800 0 0 0 6.400 21h11.200a1.800 1.800 0 0 0 1.600-2.700L14 9V3M7.500 15h9"/>',
  done: '<circle cx="12" cy="12" r="9"/><path d="M8 12.300l2.800 2.800L16 9.500"/>',
  refused: '<circle cx="12" cy="12" r="9"/><path d="M5.800 5.800l12.400 12.400"/>',
  differ: '<path d="M5 9h14M5 15h14M16.500 4.500l-9 15"/>',
  failed: '<circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/>',
  working: '<path d="M12 3a9 9 0 1 0 9 9"/>',
  raw: '<path d="M8 7l-5 5 5 5M16 7l5 5-5 5"/>',
  down: '<path d="M12 5v14M6 13l6 6 6-6"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  angle: '<path d="M4 19h16M4 19L15 5"/><path d="M12.500 19a9 9 0 0 0-3-6.700"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3.500 6h.01M3.500 12h.01M3.500 18h.01"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  send: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  cube: '<path d="M12 3l8 4.500v9L12 21l-8-4.500v-9zM4 7.500l8 4.500 8-4.500M12 12v9"/>',
  top: '<rect x="5" y="4" width="14" height="16" rx="1.500"/><path d="M9 9h6"/>',
  side: '<rect x="3" y="11" width="18" height="6" rx="1.500"/><path d="M12 4v4"/>',
  ruler: '<path d="M3 16L16 3l5 5L8 21zM7.500 11.500l2 2M10.500 8.500l2 2M13.500 5.500l2 2"/>',
  reach: '<path d="M4 20A16 16 0 0 1 20 4M4 20h16V4"/><path d="M10 20a10 10 0 0 1 10-10"/>',
  upload: '<path d="M12 16V4M7 9l5-5 5 5M4 20h16"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h8"/>',
  play: '<path d="M8 5l11 7-11 7z"/>',
  pause: '<path d="M8 5v14M16 5v14" stroke-width="4"/>',
};
ICONS.route = ICONS.skku_robot;

const $ = id => document.getElementById(id);
const html = value => String(value ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const icon = name => `<svg class="i" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>`;
const NAMES = {supervisor: "Supervisor", cau_process: "중앙대", skku_robot: "성균관대", unist_task: "UNIST"};
const SOURCES = {"사용자": "user", "중앙대": "cau_process", "성균관대": "skku_robot", "Supervisor": "supervisor", "연습용": "practice"};
const face = (who, title, small = "") => `<span class="face ${who} ${small}" role="img" title="${html(title)}" aria-label="${html(title)}">${icon(who)}</span>`;
const clock = seconds => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
const PLATE = {length_mm: 150, width_mm: 105, thickness_mm: 10};
let state = null, plan = null, scene = null, check = null, shown = [];

async function send(action, body = {}) {
  const response = await fetch(`/dashboard/api/work/${action}`, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const answer = await response.json();
  if (!response.ok) throw new Error(answer.message || "처리하지 못했습니다.");
  return answer;
}

/** 서버는 바뀐 것이 있을 때 답합니다. 타이머로 묻지 않아 창이 가려져 있어도 늦지 않습니다. */
async function follow() {
  while (true) {
    try {
      const response = await fetch(`/dashboard/api/work?seen=${state?.stamp || ""}&have=${encodeURIComponent(plan?.plan_id || "")}`), before = state?.stamp;
      state = await response.json();
      if (state.stamp === before) continue;
      if (!state.plan_id) setPlan(null);
      else if (state.plan) setPlan(state.plan);
      render();
    } catch (error) {
      console.error(error);
      $("headline").innerHTML = `<span class="no">${icon("failed")}연결 끊김</span>`;
      state = null;
      await new Promise(done => setTimeout(done, 2000));
    }
  }
}

function setPlan(next) {
  if (next?.plan_id === plan?.plan_id) return;
  plan = next;
  scene?.show(plan?.input.specimen || PLATE, plan);
  document.querySelectorAll("[data-layer]").forEach(button => scene?.toggle(button.dataset.layer, button.ariaPressed === "true"));
  // Supervisor가 결과를 눈으로 확인하도록, 사용자가 보는 것과 같은 그림을 보냅니다.
  if (scene && plan?.possible && state.busy && state.model) send("picture", {plan_id: plan.plan_id, images: scene.photos()}).catch(console.error);
}

function lineHtml(line) {
  if (line.who === "user" || line.who === "note") return `<div class="say ${line.who}">${html(line.text)}</div>`;
  if (line.who === "supervisor") return `<div class="say supervisor">${face("supervisor", line.by === "LLM" ? "Supervisor (LLM)" : "Supervisor (규칙)")}<p>${html(line.text)}</p></div>`;
  const checking = line.agent === "supervisor", refused = line.state === "refused";
  const mark = checking && refused ? "differ" : line.state;
  const meaning = checking ? {done: "지시와 일치", refused: "지시와 불일치"}[line.state] : {working: "진행 중", done: "완료", refused: "불가", failed: "실패"}[line.state];
  const chips = (line.values || []).map(([name, value]) => `<span class="chip"><i>${html(name)}</i>${html(value)}</span>`).join("")
    + (line.by === "연습용" ? `<span class="chip practice" title="중앙대 답이 아닌 시험용 숫자">${icon("practice")}연습용</span>` : "");
  return `<div class="step">${face(line.agent, `${NAMES[line.agent]} · ${line.via}${line.seconds != null ? ` · ${line.seconds}초` : ""}`)}<div>
    <div class="top">${checking ? "검토" : NAMES[line.agent]}${line.by === "LLM" ? `<span class="spark" title="LLM이 그림과 실측값을 보고 판단">${icon("supervisor")}</span>` : ""}${line.order ? `<button type="button" class="peek" title="${line.order.by === "LLM" ? "LLM 출력 원문" : "보낸 지시"}" aria-label="원문">${icon("raw")}</button>` : ""}<span class="state ${line.state}" role="img" title="${meaning}" aria-label="${meaning}">${icon(mark)}</span></div>
    ${chips ? `<div class="chips">${chips}</div>` : ""}${line.text ? `<p>${html(line.text)}</p>` : ""}
    ${line.picture ? `<img src="/dashboard/api/work/picture?plan=${encodeURIComponent(line.picture)}" alt="Supervisor가 본 3D 그림">` : ""}
    ${line.order ? `<code>${html(line.order.text)}</code>` : ""}</div></div>`;
}

function render() {
  const {lines, busy, table} = state, last = lines.at(-1), ready = Boolean(plan?.possible), job = plan?.input;
  // 바뀐 줄만 새로 그립니다. 펼쳐 둔 원문이나 이미 뜬 그림은 그대로 둡니다.
  const parts = lines.map(lineHtml), box = $("lines");
  while (box.children.length > parts.length) box.lastElementChild.remove();
  parts.forEach((text, k) => {
    if (shown[k] === text && box.children[k]) return;
    const node = document.createRange().createContextualFragment(text).firstElementChild;
    box.children[k] ? box.children[k].replaceWith(node) : box.append(node);
  });
  shown = parts;
  $("send").disabled = busy;
  $("via").textContent = state.via;
  $("brain").textContent = state.model ? state.model.split("/").at(-1) : "LLM 꺼짐";

  const hints = busy ? [] : !lines.length ? ["6 mm 엔드밀, 슬롯 3개, 깊이 1 mm", "AL6061 판재에 방열용 홈", "슬롯 4개, 길이 120 mm"]
    : ready ? [`슬롯 ${job.slot_count + 1}개로`, `깊이 ${job.depth_mm / 2} mm로`, `${job.direction === "y" ? "세로" : "가로"} 방향으로`]
    : plan && Object.keys(plan.suggestion).length ? ["이 값으로 진행"] : [];
  $("hints").replaceChildren(...hints.map(text => Object.assign(document.createElement("button"), {type: "button", textContent: text, onclick: () => say(text)})));
  box.scrollTo({top: box.scrollHeight, behavior: "smooth"});

  const working = busy && last?.state === "working" ? last.agent : busy ? "supervisor" : "", sent = state.uploads.filter(item => item.plan_id === state.plan_id);
  document.querySelectorAll("#agents li").forEach(item => {
    item.classList.toggle("busy", item.dataset.agent === working);
    if (item.dataset.agent === "unist_task") item.classList.toggle("ok", sent.length > 0);
  });

  $("table").innerHTML = table.map(row => `<tr><td>${html(row.label)}</td><td class="value">${row.note ? `<small title="${html(row.note)}">${icon("down")}</small>` : ""}${html(row.value)}</td><td class="who">${face(SOURCES[row.from], row.from === "연습용" ? "연습용 숫자" : `${row.from}가 정함`, "small")}</td></tr>`).join("");
  $("notes").innerHTML = (plan?.notes || []).map(note => `<li>${icon("refused")}${html(note)}</li>`).join("");

  check = lines.findLast(line => line.agent === "supervisor" && line.plan_id === state.plan_id);
  $("headline").innerHTML = !plan ? "" : ready ? `<span title="가공 시간">${icon("clock")}${clock(plan.seconds)}</span><span title="관절 한계까지 남은 각도">${icon("angle")}${plan.joint_margin_deg}°</span>` : `<span class="no">${icon("refused")}${html(plan.message)}</span>`;
  $("player").hidden = $("files").hidden = !ready;
  $("gcode").textContent = ready ? plan.gcode : "";
  for (const [kind, name, hint] of [["lifted", "시험용", "시편 10 mm 위에서만 움직임"], ["real", "가공용", "시편을 실제로 깎음"]]) {
    const button = document.querySelector(`[data-file="${kind}"]`), done = sent.some(item => item.lifted === (kind === "lifted"));
    button.innerHTML = icon(done ? "done" : state.aarb ? "upload" : "copy") + name;
    button.title = `${hint} · ${done ? "AARB에 등록됨" : state.aarb ? "AARB에 올리기" : "복사"}`;
    button.disabled = busy;
    button.classList.toggle("sent", done);
  }
}

async function say(text) {
  if (!text.trim() || state?.busy) return;
  $("text").value = "";
  try { await send("say", {text}); } catch (error) { note(error.message); }
}

function note(text) {
  $("lines").insertAdjacentHTML("beforeend", `<div class="say note">${html(text)}</div>`);
  $("lines").scrollTop = $("lines").scrollHeight;
}

/** AARB 주소가 있으면 올리고, 없으면 복사합니다. 실제로 깎거나 검토에서 걸린 G-code는 한 번 더 묻습니다. */
async function handOver(kind) {
  if (!state.aarb) {
    await navigator.clipboard.writeText(kind === "lifted" ? plan.lifted_gcode : plan.gcode);
    return note(`${kind === "lifted" ? "시험용" : "가공용"} G-code 복사됨`);
  }
  const doubted = check?.state === "refused";
  if (kind === "real" || doubted) {
    const box = $("confirm");
    box.querySelector("h2").textContent = kind === "real" ? "가공용 G-code 올리기" : "시험용 G-code 올리기";
    $("doubt").textContent = doubted ? `검토 불일치: ${check.text}` : "";
    box.querySelector("ul").hidden = kind !== "real";
    box.returnValue = "no";
    box.showModal();
    await new Promise(done => box.addEventListener("close", done, {once: true}));
    if (box.returnValue !== "yes") return;
  }
  try { await send("upload", {lifted: kind === "lifted"}); } catch (error) { note(error.message); }
}

async function agents() {
  try {
    const rows = (await (await fetch("/dashboard/api/agents")).json()).agents;
    for (const row of rows) document.querySelector(`#agents [data-agent="${row.id}"]`)?.classList.toggle("off", row.status === "offline");
  } catch { /* 다음 차례에 다시 봅니다. */ }
  setTimeout(agents, 15000);
}

$("agents").innerHTML = Object.entries(NAMES).map(([id, name]) => `<li data-agent="${id}">${face(id, name)}${name}</li>`).join("");
document.querySelectorAll("[data-icon]").forEach(item => { item.innerHTML = icon(item.dataset.icon); });
try {
  scene = new MillingScene($("view"), view => {
    $("seek").value = view.duration ? view.time / view.duration * 1000 : 0;
    $("clock").textContent = `${clock(view.time)} / ${clock(view.duration)}`;
    const mark = view.playing && view.time < view.duration ? "pause" : "play";
    if ($("play").dataset.mark !== mark) { $("play").dataset.mark = mark; $("play").innerHTML = icon(mark); }
  });
  scene.show(PLATE, null);
} catch (error) {
  $("headline").innerHTML = `<span class="no">${icon("failed")}3D 불가 · 브라우저의 하드웨어 가속을 켜세요</span>`;
  console.error(error);
}
$("play").onclick = () => { if (scene.time >= scene.duration) scene.seek(0); scene.playing = !scene.playing; scene.onTime(scene); };
$("seek").oninput = event => { scene.playing = false; scene.seek(event.target.value / 1000 * scene.duration); };
document.querySelectorAll("[data-look]").forEach(button => { button.onclick = () => scene?.look(button.dataset.look); });
document.querySelectorAll("[data-layer]").forEach(button => { button.onclick = () => { button.ariaPressed = String(button.ariaPressed !== "true"); scene?.toggle(button.dataset.layer, button.ariaPressed === "true"); }; });
document.querySelectorAll("[data-file]").forEach(button => { button.onclick = () => handOver(button.dataset.file); });
$("lines").onclick = event => {
  if (event.target.tagName === "IMG") event.target.classList.toggle("big");
  if (event.target.closest(".peek")) event.target.closest(".step").classList.toggle("open");
};
$("say").onsubmit = event => { event.preventDefault(); say($("text").value); };
$("text").onkeydown = event => { if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); say(event.target.value); } };
$("reset").onclick = async () => { try { await send("reset"); } catch (error) { note(error.message); } };
follow();
agents();
