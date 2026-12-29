"use strict";

// 3D를 사용할 수 없는 환경에서도 조건·통신 기록·G-code를 조회할 수 있습니다.
function createMachiningView(request, alertUser, refresh, controls) {
  const plate = {length_mm:150,width_mm:105,thickness_mm:10};
  const exampleHoles = [[75,10,11],[75,95,11]];
  const reference = $("unist-reference");
  const clock = seconds => String(Math.floor(seconds / 60)).padStart(2,"0") + ":" + String(Math.floor(seconds % 60)).padStart(2,"0");
  let active = false, state, plan, scene, loading, pending, pictured, offered, selected = "preview";
  function view(name) {
    selected = name;
    const show = active && name !== "events";
    document.body.classList.toggle("work-visible", show);
    $("work-area").hidden = !show;
    $("trace-area").hidden = show;
    if (show) {
      document.querySelector(".launch-panel").hidden = true;
      $("direct-open").ariaExpanded = "false";
    }
    document.querySelectorAll("[data-view]").forEach(b => b.ariaPressed = String(b.dataset.view === name));
    document.querySelectorAll(".work-pane").forEach(p => p.hidden = p.id !== name);
    $("slot-code").scrollTop = 0;  // 시험용인지 가공용인지는 파일 맨 앞에 적혀 있습니다.
    if (show && name === "preview") {
      if (!loading) loading = startScene();
      else scene?.fit();
    }
  }
  function mode(on) {
    active = on;
    $("workspace-nav").hidden = !on;
    state = plan = pictured = offered = null;
    reference.ariaPressed = "false";
    $("reference-note").hidden = true;
    scene?.show(plate,null);
    view(on ? "preview" : "events");
  }
  function reportTime(s) {
    $("seek").value = s.duration ? s.time / s.duration * 1000 : 0;
    $("clock").textContent = clock(s.time) + " / " + clock(s.duration) + " · " + s.rate + "×";
    const button = $("play");
    button.title = button.ariaLabel = s.time >= s.duration ? "다시 재생" : s.playing ? "일시 정지" : "재생";
    button.dataset.playing = String(s.playing);
  }
  async function startScene() {
    try {
      const {MillingScene} = await import("./scene.js");
      let gantry;
      try {
        const {loadGantry} = await import("./gantry.js");
        gantry = await loadGantry();
      } catch (error) {
        console.warn("UNIST CAD", error);
        alertUser("UNIST 모델을 불러오지 못해 시편과 공구만 표시합니다.");
        document.querySelectorAll('[data-look="전체"],[data-look="로봇"]').forEach(button => button.hidden = true);
        selectCamera("기본");
      }
      scene = new MillingScene($("mill-host"),reportTime,gantry,$("cut-detail"));
      scene.side = document.querySelector('[data-look][aria-pressed="true"]').dataset.look;
      display();
    } catch {
      $("no-gl").hidden = false;
      $("no-gl").textContent = "3D 가속을 사용할 수 없습니다. 가공 조건과 G-code는 위 탭에서 확인하세요.";
      $("camera-tools").hidden = true;
    }
  }
  function display() {
    const spec = plan?.input.specimen || plate;
    $("mill-heading").textContent = plan?.possible
      ? "슬롯 " + plan.slots.length + "개 · 깊이 " + plan.input.depth_mm + " mm"
      : scene?.gantry ? "UNIST 갠트리 로봇" : "시편 미리보기";
    $("mill-size").textContent = [spec.length_mm,spec.width_mm,spec.thickness_mm].join(" × ") + " mm";
    $("layers").hidden = $("player").hidden = !scene || !plan?.possible;
    if (!scene) return;
    reference.hidden = !scene.gantry || spec.length_mm !== plate.length_mm || spec.width_mm !== plate.width_mm || !!spec.holes;
    const example = !reference.hidden && reference.ariaPressed === "true";
    $("reference-note").hidden = !example;
    scene.show(example ? {...spec,holes:exampleHoles} : spec,plan,example);
    document.querySelectorAll("[data-layer]").forEach(b => scene.toggle(b.dataset.layer,b.ariaPressed === "true"));
    if (!example && plan?.possible && state?.model && state.busy && pictured !== plan.plan_id) {
      pictured = plan.plan_id;
      try {
        request("/dashboard/api/work/" + state.id + "/picture",{plan_id:plan.plan_id,images:scene.photos()})
          .catch(() => alertUser("3D 그림을 전송하지 못해 수치로만 검토합니다."));
      } catch { alertUser("3D 그림을 만들 수 없어 수치로만 검토합니다."); }
    }
  }
  function showParams() {
    $("param-info").textContent = plan ? plan.possible ? "계획 " + plan.plan_id + " · 왼쪽 위 모서리가 원점입니다." : plan.message : "경로가 생성되면 각 조건의 값과 출처를 확인할 수 있습니다.";
    $("param-rows").replaceChildren(...state.table.map(row => {
      const tr = document.createElement("tr");
      for (const text of [row.label,row.value,row.from,row.note || "—"]) tr.append(chatElement("td","",text));
      return tr;
    }));
    $("plan-notes").replaceChildren(...(plan?.notes || []).map(n => chatElement("li","",n)));
  }
  function lifted() { return $("file-kind").value === "lifted"; }
  function showFile() {
    const ready = !!plan?.possible && state.reviewed && !state.busy;
    const sent = state.uploads.some(row => row.plan_id === plan?.plan_id && row.lifted === lifted());
    $("slot-code").textContent = plan?.possible ? plan[lifted() ? "lifted_gcode" : "gcode"] : "";
    $("code-save").disabled = $("code-copy").disabled = !ready;
    $("upload").hidden = !state.aarb;
    $("upload").disabled = !ready || state.practice || sent || !!pending || state.uploading;
    $("upload").textContent = sent ? "올리기 완료" : pending || state.uploading ? "올리는 중" : "UNIST에 올리기";
    $("file-note").textContent = !plan ? "슬롯 계획을 생성하면 이곳에서 파일을 확인할 수 있습니다." :
      !plan.possible ? plan.message : !ready ? "현재 지시의 검토를 통과한 결과만 저장하고 올릴 수 있습니다." :
      state.practice ? "연습용 조건으로 생성한 계획은 UNIST에 올릴 수 없습니다." :
      plan.names[$("file-kind").value] + (state.aarb ? "" : " · UNIST 업로드 연결 미설정");
  }
  function update(data, next) {
    const first = !state, changed = first || plan?.plan_id !== next?.plan_id;
    state = data;
    plan = next;
    reference.disabled = state.busy;
    if (changed) {
      reference.ariaPressed = "false";
      $("file-kind").value = "lifted";
      showParams();
      display();
    }
    $("review-state").textContent = state.busy ? "처리 중" : !plan ? "계획 대기" :
      !plan.possible ? "조건 확인 필요" : state.reviewed ? state.practice ? "연습용 · 검토 완료" : "검토 완료" : "재검토 필요";
    showFile();
    // 대화에서 올리라고 하면 확인 창을 한 번 띄웁니다. 새로고침한 화면에서는 다시 띄우지 않습니다.
    if (first && !state.busy) offered = state.revision;
    if (state.offer && state.reviewed && !state.busy && offered !== state.revision) {
      offered = state.revision;
      $("file-kind").value = state.offer;
      showFile();
      view("code");
      $("upload").click();
    }
  }
  document.querySelectorAll("[data-view]").forEach(b => b.onclick = () => view(b.dataset.view));
  document.addEventListener("workspace:trace",() => view("events"));
  const expand = $("expand");
  function toggleWorkspace(expanded) {
    document.body.classList.toggle("expanded", expanded);
    expand.ariaPressed = String(expanded);
    expand.title = expand.ariaLabel = expanded ? "작업 영역 축소" : "작업 영역 확대";
    if (expanded) $("workspace").scrollIntoView({block:"start"});
  }
  expand.onclick = () => toggleWorkspace(expand.ariaPressed !== "true");
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !document.querySelector(":modal, :popover-open")) toggleWorkspace(false);
  });
  $("play").onclick = () => {
    if (scene.time >= scene.duration) scene.seek(0);
    scene.playing = !scene.playing;
    reportTime(scene);
  };
  $("seek").oninput = event => { scene.playing = false; scene.seek(event.target.value / 1000 * scene.duration); };
  function selectCamera(name) {
    scene?.look(name);
    document.querySelectorAll("[data-look]").forEach(button => button.ariaPressed = String(button.dataset.look === name));
  }
  $("cut-detail").onclick = () => selectCamera("기본");
  document.querySelectorAll("[data-look]").forEach(b => b.onclick = () => selectCamera(b.dataset.look));
  document.querySelectorAll("[data-layer]").forEach(b => b.onclick = () => {
    b.ariaPressed = String(b.ariaPressed !== "true");
    scene?.toggle(b.dataset.layer,b.ariaPressed === "true");
  });
  reference.onclick = () => {
    const {time,playing} = scene;
    reference.ariaPressed = String(reference.ariaPressed !== "true");
    display();
    scene.playing = playing;
    scene.seek(time);
  };
  $("file-kind").onchange = showFile;
  $("code-copy").onclick = async () => {
    try { await navigator.clipboard.writeText($("slot-code").textContent); toast("G-code를 복사했습니다."); }
    catch { getSelection().selectAllChildren($("slot-code")); toast("Ctrl+C로 복사하세요."); }
  };
  $("code-save").onclick = () => {
    const link = document.createElement("a");
    link.download = plan.names[$("file-kind").value];
    link.href = URL.createObjectURL(new Blob([$("slot-code").textContent], {type:"text/plain;charset=utf-8"}));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href),1000);
  };
  $("upload").onclick = async () => {
    const dialog = $("file-confirm");
    const data = {plan_id:plan.plan_id,lifted:lifted(),confirm:true}, session = state;
    $("file-title").textContent = data.lifted ? "시험용을 UNIST에 올릴까요?" : "실제로 깎는 가공용을 UNIST에 올릴까요?";
    $("file-summary").textContent = plan.names[$("file-kind").value] + " · 공구 " +
      plan.input.tool_diameter_mm + " mm · 슬롯 " + plan.slots.length + "개 · 깊이 " + plan.input.depth_mm + " mm";
    dialog.returnValue = "";
    dialog.showModal();
    dialog.onclose = async () => {
      if (dialog.returnValue !== "yes" || session !== state || pending) return;
      const signal = direction => document.dispatchEvent(new CustomEvent("upload", {detail:direction}));
      pending = session.uploading = true;
      controls();
      alertUser();
      showFile();
      signal("request");
      try {
        // 등록과 원본 대조까지 세 번의 AARB 요청을 기다립니다.
        await request("/dashboard/api/work/"+session.id+"/upload",data,100000);
        signal("response");
      } catch (error) { signal("error"); alertUser(error.message); }
      finally {
        pending = session.uploading = false;
        await refresh();
      }
    };
  };
  return {view,mode,update};
}
