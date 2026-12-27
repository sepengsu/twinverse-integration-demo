"use strict";
// No synthetic position interpolation. The XY plot uses reported task samples.
// The image overlay uses the tool transform projected in the same rendered frame.
const $ = id => document.getElementById(id);
const text = (id, value) => { const node=$(id); if(node.textContent!==String(value)) node.textContent=value; };
const fmt = (n, digits=0) => n==null ? "—" : Number(n).toLocaleString("en-US",{maximumFractionDigits:digits});
const base="/dashboard/api/";
const api=async (name,init={})=>{
  const r=await fetch(base+name,{cache:"no-store",...init});
  if(!r.ok) throw Error("요청을 확인하세요 ("+r.status+")");
  return r.json();
};
const stage=$("stage");
function fit() {
  const scale=Math.min(innerWidth/1600,innerHeight/900);
  stage.style.transform="translate(-50%,-50%) scale("+scale+")";
}
fit(); window.addEventListener("resize",fit);
$("fullscreen").onclick=async()=>document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();

let current=null, events=[], endpointReady=false, online=false, sending=false;
let cameraMode="auto", zooming=false, frameAt=-Infinity, pose=null, frame=null, canvasJob="", flashUntil=0;
let sourceOK=false, problem="", knownConfig=false;
let trail=[], xy=[], lastCameraSample=0, painted=false;
const ctx=$("view").getContext("2d",{alpha:false});
const inset=$("other").getContext("2d",{alpha:false});
const live=()=>performance.now()-frameAt<1800;
const tcp=()=>events.findLast(e=>e.kind==="task_progress")?.data || {};
const pending=()=>current?.status==="working";
function displayCamera(){
  if(!frame || !pose) return;
  const zoom = cameraMode==="zoom" || (cameraMode==="auto" && zooming);
  const w=frame.width/2,h=frame.height;
  ctx.drawImage(frame,zoom?w:0,0,w,h,0,0,1120,630);
  $("inset").hidden=!zoom;
  if(zoom){
    inset.drawImage(frame,0,0,w,h,0,0,392,220);
    if(trail.length && painted){
      ctx.beginPath();
      for(const p of trail) p[2]?ctx.moveTo(p[0],p[1]):ctx.lineTo(p[0],p[1]);
      ctx.lineJoin="round";ctx.lineCap="round";
      ctx.strokeStyle="rgba(6,40,63,.74)";ctx.lineWidth=8;ctx.stroke();
      ctx.strokeStyle="#35f4d0";ctx.lineWidth=4.2;ctx.stroke();
    }
    const [x,y]=pose;
    ctx.beginPath();ctx.arc(x*1120,y*630,7,0,Math.PI*2);ctx.fillStyle="#ff8238";ctx.fill();
    ctx.strokeStyle="#fff";ctx.lineWidth=3;ctx.stroke();
  }
  const operation=pending() && tcp().tcp_command;
  const control=operation?.op==="move" ? "UNIST → Unity   ·   F"+fmt(operation.feed_mm_min)+"   |   " : "";
  text("frameLabel",control+(zoom ? (painted?"공구 중심 궤적":"공구 중심 확대") : "UNIST 갠트리 전경"));
}
for(const name of ["auto","overview","zoom"]) $(name).onclick=()=>{
  cameraMode=name;
  for (const k of ["auto","overview","zoom"]) $(k).setAttribute("aria-pressed",String(k===name));
  displayCamera();
};
function connect(){
  const ws = new WebSocket((location.protocol==="https:"?"wss://":"ws://")+location.host+base+"show/camera");
  ws.binaryType="arraybuffer";
  let decoding=false;
  ws.onmessage=async e=>{
    if(decoding||typeof e.data==="string"||e.data.byteLength<=28)return;
    decoding=true;
    try{
      const dv=new DataView(e.data);
      const next=Array.from({length:7},(_,i)=>dv.getFloat32(i*4));
      const bitmap=await createImageBitmap(new Blob([e.data.slice(28)],{type:"image/jpeg"}));
      if(ws.readyState!==WebSocket.OPEN){bitmap.close();return;}
      const now=performance.now();
      frame?.close();frame=bitmap;pose=next;frameAt=now;
      if(pending() && (pose[5]>0 || pose[6]>0) && current?.state?.artifacts?.surface_path){
        const p=[pose[0]*1120,pose[1]*630];
        const origin=tcp().origin_tcp_mm;
        if(origin?.length===3){
          const xyz=origin.map((x,i)=>pose[i+2]-x);
          const prev=xy.at(-1);
          if(!prev || Math.hypot(...xyz.map((v,i)=>v-prev[i]))>.04){
            xy.push(xyz);
            if(xy.length>2500)xy.shift();
          }
        }
        const q=trail.at(-1);
        if (!q || Math.hypot(p[0]-q[0],p[1]-q[1])>.45){
          trail.push([...p, !q || now-lastCameraSample>450]);
          if(trail.length>2500)trail.shift();
        }
        lastCameraSample=now;
        painted=trail.length>1;
        zooming=true;
      }
      if(!current?.state?.artifacts?.task_result?.stop_confirmed)text("rpm",fmt(Math.abs(pose[5])));
      displayCamera();
    }catch{frameAt=-Infinity}
    finally{decoding=false}
  };
  ws.onclose=()=>{frameAt=-Infinity;setTimeout(connect,1700)};
}
function route(a,b,link,summary,when){
  text("from",a);text("to",b);text("channel",link);text("payload",summary);
  text("time",when?new Date(when).toLocaleTimeString("ko-KR",{hour12:false}):"");
}
function actor(who,action,percent=0){
  text("owner",who);text("doing",action);
  $("meter").firstElementChild.style.width=percent+"%";
}
function linePath(points){
  return points.map(([x,y],i)=>(i?"L":"M")+(233.5+x*8.3).toFixed(2)+" "+(72.5-y*6.4).toFixed(2)).join("");
}
function drawPath(path,result){
  const targets=path.targets.map(t=>t.position);
  $("plan").setAttribute("d",linePath(targets));
  const rows=result?.trace ? [...result.trace] : [];
  if(!result?.trace) for(const e of events){
    if(e.kind==="task_progress" && e.data.trace?.length)rows.splice(e.data.trace_offset,rows.length,...e.data.trace);
  }
  const points=(!result && xy.length && live()) ? xy : rows.map(row=>row.slice(1,4));
  $("actual").setAttribute("d",linePath(points));
  const end=points.at(-1);
  $("dot").setAttribute("visibility",end?"visible":"hidden");
  if(end){
    $("dot").setAttribute("cx",233.5+end[0]*8.3);
    $("dot").setAttribute("cy",72.5-end[1]*6.4);
    text("coords",["X","Y","Z"].map((s,i)=>s+"   "+(+end[i].toFixed(2)).toFixed(2)).join("        ")+"   mm");
  }else{
    text("coords","작업 원점 기준    X ±22 mm     Y ±8 mm     간격 8 mm");
  }
}
function drawTable(report){
  const table=$("candidates").querySelector("tbody");
  const key=current.global_task_id;
  if(table.dataset.id===key)return;
  const rows=[...report.table.rows].sort((a,b)=>a.candidate.localeCompare(b.candidate));
  table.replaceChildren();
  for(const row of rows){
    const line=table.insertRow();
    const selected=row.candidate===report.metadata.selected;
    if(selected)line.className="selected";
    for(const value of [row.candidate,fmt(row.ra_um,2),fmt(row.mrr_mm3_min,1),selected?"선택":"조건 충족"])line.insertCell().textContent=value;
  }
  table.dataset.id=key;
}
function refresh(){
  const w=current, a=w?.state?.artifacts??{}, report=a.process_plan?.cau_report;
  const cond=a.machining_conditions, path=a.surface_path,result=a.task_result;
  const sample=tcp(), cmd=sample.tcp_command;
  const unist=events.some(e=>e.kind==="delegation_started"&&e.capability==="task_execution");
  const working=pending();
  const finished=w?.status==="completed"&&result?.simulation_completed&&result.stop_confirmed===true&&result.pending_after_stop===0&&result.rpm_after_stop===0;
  const failed=!!w&&!working&&!finished;
  const executing=working && sample.phase==="running";
  const pct=finished?100:Math.min(99,Math.round((sample.progress||0)*100));
  const winner=report?.metadata?.selected;
  const sent=events.findLast(e=>e.kind==="task_progress"||e.kind==="http_response" && (e.data.final_poll||e.data.method==="POST")||e.kind==="http_request"&&e.data.method==="POST");
  const when=sent?.timestamp;
  const step=!w?-1:finished?4:executing||result?.operator_approved?3:unist?2:path?1:cond&&events.some(e=>e.kind==="delegation_started"&&e.capability==="surface_path_planning")?1:0;
  const hold=working && events.at(-1)?.kind==="presentation_hold";
  let left=0;
  if(hold)left=Math.max(0,events.at(-1).data.seconds-(Date.now()-Date.parse(events.at(-1).timestamp))/1000);
  if(canvasJob!==(w?.global_task_id||"")){
    canvasJob=w?.global_task_id||"";trail=[];xy=[];painted=false;lastCameraSample=0;
    zooming=false;flashUntil=0;
  }
  if(working && (sample.phase==="running" || sample.phase==="waiting_approval"))zooming=true;
  text("s2",result?.stop_confirmed?"정지 후 스핀들":"Unity 스핀들 지령");
  if(result?.stop_confirmed && live())text("rpm",fmt(result.rpm_after_stop));
  if(!working && zooming){
    if(!flashUntil)flashUntil=performance.now()+3200;
    if(performance.now()>=flashUntil)zooming=false;
  }
  const values=[winner?"후보 "+winner+" · F"+fmt(cond?.feed_rate_mm_min):"후보 비교",
    path?path.pass_count+"줄 · 경로점 "+path.targets.length+"개":"경로 생성",
    result?.operator_approved||executing?"승인 완료":sample.phase==="waiting_approval"?"승인 대기":failed?"작업 확인":"도달 검사",
    finished?"정지 확인 · 0 rpm":failed?"완료 미확인":executing?"경로 실행 "+pct+"%":"실행 대기"];
  for(let i=0;i<4;i++){
    const done=step>i;
    $("p"+i).className=step===i?(failed?"error":"active"):done?"done":"";
    $("p"+i).querySelector("i").textContent=done?"✓":i+1;
    text("v"+i,values[i]);
  }
  text("ownerLabel",failed?"현장 확인 필요":finished?"처리 결과":hold?"결과 설명":"현재 담당");
  text("elapsed",hold?"설명 시간  "+left.toFixed(1)+"초":finished?fmt(result.executed_seconds,1)+"초 실행":executing?"진입 포함 "+(cmd?.segment??1)+" / "+(cmd?.segments??"—")+" 구간":"");
  document.querySelector(".actor").classList.toggle("error",failed);
  text("job",w?w.global_task_id:"트윈 전용 · AL6061");
  $("intro").hidden=!!path||!!report;
  $("candidates").hidden=!report||!!path;
  $("trace").hidden=!path;
  if(path){
    text("rtitle",executing?"실시간 경로 추적":finished?"실행 경로 비교":"성균관대 가공 경로");
    text("rnote","XY 평면 · mm");drawPath(path,result);
  }else if(report){
    text("rtitle","중앙대 공정조건 비교");text("rnote","합성 데이터");drawTable(report);
  }else{
    text("rtitle","시연 조건");text("rnote","AL6061");
  }
  text("feed",fmt(cmd?.feed_mm_min??result?.feed_rate_mm_min??path?.feed_rate_mm_min??cond?.feed_rate_mm_min));
  text("length",fmt(path?.path_length_mm,1));text("pct",w?pct:"—");
  text("s4",finished?"종료 후 대기점":"트윈 진행률");
  text("u4",finished?"개":"%");
  if(finished)text("pct",result.pending_after_stop);
  const F=fmt(cond?.feed_rate_mm_min),S=fmt(cond?.spindle_speed_rpm);
  if(!w){
    actor("Supervisor",endpointReady&&live()?"세 기관이 연결됐습니다. 시연을 시작하세요.":"카메라와 세 기관의 연결을 확인합니다.");
    route("Supervisor","중앙대","요청 예정","AL6061 · 공정조건 비교 요청");
  }else if(failed){
    actor("작업 종료",result?.stop_confirmed?"정지를 확인했습니다. 기록을 확인하세요.":"완료를 확인하지 못했습니다. 현장을 확인하세요.");
    route(unist?"UNIST":path||step===1?"성균관대":"중앙대","Supervisor","결과 확인",String(result?.message||w.error||"작업 취소 또는 실패 · 통신 기록 확인").slice(0,35),when);
  }else if(finished){
    actor("통합 시연 완료","대기점 0개 · 회전수 0 rpm · 정지 확인",100);
    route("UNIST","Supervisor","로컬 HTTP","최종 위치 오차 "+fmt(result.final_error_mm,3)+" mm · 실행 결과 수신",when);
  }else if(executing){
    actor("Unity 트윈","공구 이동 중   "+pct+"%   ·   "+F+" mm/min",pct);
    route("UNIST","Supervisor","로컬 HTTP",cmd?.op==="move"?"이동 보고 · 목표 ("+cmd.target_mm.join(", ")+") mm":"트윈 실행 상태 보고",when);
  }else if(sample.phase==="waiting_approval"){
    actor("UNIST 작업자","원점과 경로 확인 후 작업자 콘솔에서 승인");
    route("UNIST","Supervisor","로컬 HTTP","도달 검사 통과 · 최소 관절 여유 "+fmt(cmd?.margin_deg,2)+"°",when);
  }else if(unist){
    actor("UNIST","공구의 도달 가능 범위를 검사하고 있습니다.");
    route("Supervisor","UNIST","로컬 HTTP","트윈 실행 요청 · 경로점 "+(path?.targets?.length??"—")+"개",when);
  }else if(path){
    actor("성균관대","이송 "+F+" mm/min으로 "+path.pass_count+"줄 왕복 경로 생성",hold?100-left*25:100);
    route("성균관대","Supervisor","로컬 HTTP",path.targets.length+"개 경로점 전송 · 전체 "+fmt(path.path_length_mm,1)+" mm",when);
  }else if(step===1){
    actor("성균관대","중앙대의 조건으로 경로를 계산합니다.");
    route("Supervisor","성균관대","로컬 HTTP","이송 "+F+" mm/min · 회전수 "+S+" rpm",when);
  }else if(cond){
    actor("중앙대","후보 "+winner+" 선택 · 허용 범위에서 재료 제거율 최대",hold?100-left*25:100);
    route("중앙대","Supervisor","로컬 HTTP","이송 "+F+" mm/min · 회전수 "+S+" rpm",when);
  }else{
    actor("중앙대","가공 조건을 비교하고 있습니다.");
    route("Supervisor","중앙대","로컬 HTTP","AL6061 · Ra 0.7 µm 이하",when);
  }
}
function tick(){
  const camera=live();
  $("camError").hidden=camera;
  if(!camera){
    text("rpm","—");
    text("camError",knownConfig && !sourceOK?"실행 창에서 demo.cmd show를 시작하세요.":"Unity 카메라 신호 대기 중");
  }
  $("net").classList.toggle("ok",online&&sourceOK);
  text("net",online && sourceOK?"로컬 HTTP":knownConfig&&!sourceOK?"전용 실행 필요":"연결 확인 중");
  $("camLive").classList.toggle("ok",camera);
  text("camLive",camera?"Unity 실시간  ·  제어 TCP/JSON":"화면 대기");
  if(!pending() && problem.startsWith("중지 요청 전송"))problem="";
  text("notice",problem||(!online?"서버 연결 확인 중":!camera?"카메라가 준비될 때까지 시연을 보류합니다.":""));
  text("go",sending?"처리 중":pending()?"작업 중지":current?"다시 시연":"시연 시작");
  $("go").classList.toggle("stop",pending());
  $("go").disabled=sending||!online||(!pending()&&(!endpointReady||!camera));
  refresh();
}
let fetching=false,again=false;
async function update(){
  if(fetching){again=true;return;}
  fetching=true;
  try{
    const s=await api("snapshot");
    const shows=s.workflows.filter(w=>w.request?.metadata?.show_view===true);
    current=shows.find(w=>w.status==="working")??shows[0]??null;
    events=s.events.filter(e=>e.global_task_id===current?.global_task_id);
    online=true;
    tick();
  }catch(e){online=false}
  finally{fetching=false;if(again){again=false;setTimeout(update,25)}}
}
async function health(){
  try{
    const s=await api("agents"), rows=s.agents;
    const unit=rows.find(a=>a.id==="unist_task")?.health;
    const u=unit?.unity;
    knownConfig=true;
    sourceOK=rows.every(r=>r.id==="supervisor"||r.transport==="http")&&u?.transport==="tcp"&&u?.port===9113;
    endpointReady=sourceOK&&rows.every(r=>r.status==="online")&&u?.instances===1&&u?.executor==="unity"
      &&u?.phase==="idle"&&u?.idle_pose?.pending===0&&!u.idle_pose.paused&&u.idle_pose.rpm===0
      &&unit.machine_run_allowed===false&&rows.find(a=>a.id==="cau_process")?.health?.backend==="demo";
  }catch{endpointReady=false}
}
$("go").onclick=async()=>{
  if(!pending()){$("setup").showModal();return}
  sending=true;tick();
  try{
    await api("workflows/"+encodeURIComponent(current.global_task_id)+"/cancel",{method:"POST"});
    problem="중지 요청 전송 · 정지 확인 중";
  }catch(e){problem=e.message}
  finally{sending=false;await update()}
};
$("begin").onclick=async()=>{
  if(sending||pending())return;
  sending=true;problem="";$("setup").close();tick();
  try{
    await health();
    if(!endpointReady || !live() || !online)throw Error("세 기관과 Unity 대기 상태를 확인하세요.");
    const data={global_task_id:"TASK-"+Date.now(),part_id:"AL6061-DEMO",goal:"Ra 0.7 µm 이하에서 생산성을 최대로 해줘",
      workflow_mode:"process_path_execution",metadata:{show_view:true,presentation_hold:$("hold").checked},
      input:{material:"AL6061",region:{x_min_mm:-22,x_max_mm:22,y_min_mm:-8,y_max_mm:8},step_over_mm:8,
        approach_height_mm:10,execution_mode:"unity_simulation"}};
    await api("workflows",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
    endpointReady=false;
  }catch(e){problem=e.message}
  finally{sending=false;await update()}
};
connect();health();update();
const stream=new EventSource(base+"events");
stream.onmessage=update;stream.onopen=update;
stream.onerror=()=>{online=false;tick()};
setInterval(update,1200);setInterval(()=>{if(!pending()&&!sending)health()},4200);setInterval(tick,125);
