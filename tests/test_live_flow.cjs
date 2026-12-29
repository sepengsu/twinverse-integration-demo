// node --test tests/test_live_flow.cjs
// 브라우저 없이도 실제 대시보드의 이벤트 분류와 담당 전환 규칙을 확인합니다.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ui = path.join(__dirname,"../src/ui");
const env = vm.createContext({
  capabilityNames:{process_planning:"공정 계획"}, statusLabel:{failed:"실패"},
  phaseText:{waiting_approval:"작업자 승인 대기",running:"실행 중"},
  agentName:id => ({unist_task:"UNIST",cau_process:"중앙대",skku_robot:"성균관대"}[id]),
  agentForNode:n => n.assigned_agent_id, completionLabel:c => c.status,
  digits:n => String(n), isRequest:e => e.kind.endsWith("_request"),
  isError:e => e.status === "failed",
});
vm.runInContext(fs.readFileSync(path.join(ui,"flow.js"),"utf8"),env);
vm.runInContext(fs.readFileSync(path.join(ui,"chat.js"),"utf8"),env);
const {isWireEvent,describeTransfer,currentOwner} = env;
test("대화는 같은 세션의 시도만 시간순으로 묶고 직접 실행은 분리한다",()=>{
  const row=(id,thread_id)=>({global_task_id:id,request:{thread_id}});
  const rows=[row("a2","A"),row("b1","B"),row("direct","A"),row("a1","A")];
  const groups=env.chatGroups(rows,{a2:{step:1},b1:{step:1},a1:{step:1}});
  assert.equal(groups.size,3);
  assert.deepEqual(Array.from(groups.get("client:A"),item=>item.row.global_task_id),["a1","a2"]);
  assert.equal(groups.get("run:direct")[0].turn,null);
  assert.equal(groups.get("client:B")[0].row.global_task_id,"b1");
});
test("대기와 취소는 해당 작업의 진행 상태와 Client 답변을 반영한다",()=>{
  const row={global_task_id:"a",request:{agent_id:"unist_task"}};
  env.snapshot={events:[
    {global_task_id:"a",kind:"task_progress",data:{phase:"waiting_approval"}},
    {global_task_id:"b",kind:"task_progress",data:{phase:"running"}},
  ]};
  assert.equal(env.chatReplies(row,{status:"working"})[0].text,"작업자 승인 대기");
  const reply=env.chatReplies({...row,status:"canceled"},{status:"failed",answer:"취소했습니다."})[0];
  assert.equal(reply.status,"canceled");
  assert.equal(reply.text,"취소했습니다.");
});
test("직접 실행 내역은 같은 작업의 기관별 요청과 응답만 순서대로 묶는다",()=>{
  const row={global_task_id:"a",request:{},status:"completed"};
  env.snapshot={events:[
    {global_task_id:"a",kind:"delegation_started",target:"cau_process",data:{constraints:{goal:"너비 3mm 슬롯"}}},
    {global_task_id:"b",kind:"delegation_started",target:"unist_task",data:{goal:"다른 작업"}},
    {global_task_id:"a",kind:"task_received",status:"completed",source:"cau_process"},
    {global_task_id:"a",kind:"delegation_started",target:"skku_robot",data:{input:{goal:"가공 경로 계산"}}},
    {global_task_id:"a",kind:"task_received",status:"completed",source:"skku_robot"},
  ]};
  const replies=env.chatReplies(row);
  assert.deepEqual(Array.from(replies,r=>r.to ? [r.to,r.text] : r.agent),
    [["cau_process","너비 3mm 슬롯"],"cau_process",["skku_robot","가공 경로 계산"],"skku_robot"]);
});
test("로컬 HTTP는 작업 접수와 마지막 상태 응답을 구분해 정지를 확인한다",()=>{
  const url = "http://127.0.0.1:9003/tasks/t1";
  const task = {status:{state:"TASK_STATE_SUBMITTED"}};
  assert.equal(isWireEvent({kind:"http_response",data:{url,method:"POST",body:{task}}}),false);
  const out = {stop_confirmed:true,pending_after_stop:0,rpm_after_stop:0};
  const body = {status:{state:"TASK_STATE_COMPLETED"},artifacts:[{name:"task_result",parts:[{data:out}]}]};
  const final = {kind:"http_response",data:{url,method:"GET",body,final_poll:true}};
  assert.ok(isWireEvent(final));
  assert.equal(describeTransfer(final,[]).channel,"로컬 HTTP");
  assert.match(describeTransfer(final,[]).payload,/정지 확인 · 대기점 0개 · 0 rpm/);
});
const workflow = {status:"working",state:{tasks:{T3:{task_node_id:"T3",assigned_agent_id:"unist_task",
  status:"working",capability:"task_execution"}}}};
const report = {id:3,kind:"task_progress",source:"unist_task",target:"supervisor",task_node_id:"T3",
  data:{phase:"running",executor:"unity",progress:.31,topic:"reply",tcp_command:{op:"move",segment:3,segments:9}}};

test("상태 조회, 내부 결과 복제, 준비 이벤트를 송수신으로 세지 않는다",()=>{
  const events = ["delegation_started","kafka_request","kafka_reply","task_received","artifact_saved",
    "http_request","http_response","workflow_finished"].map(kind=>({kind,data:{method:"GET"}}));
  assert.deepEqual(events.filter(isWireEvent).map(e=>e.kind),["kafka_request","kafka_reply"]);
});
test("중앙대가 응답한 빠른 추천과 요청 질문을 분리한다",()=>{
  const msg={id:1,kind:"kafka_request",capability:"process_planning",data:{topic:"request",
    body:{task:{message:{parts:[{data:{constraints:{goal:"Ra 0.7"}}}]}}}}};
  const out={id:2,kind:"kafka_reply",data:{topic:"reply",body:{task:{artifacts:[{name:"process_plan",
    parts:[{data:{cau_report:{metadata:{selected:"B"},table:{rows:[{candidate:"B",feed_rate_mm_min:480,spindle_speed_rpm:12000}]}}}}]}]}}}};
  assert.equal(describeTransfer(msg,[msg,out]).payload,"Ra 0.7");
  assert.match(describeTransfer(out,[msg,out]).payload,/후보 B.*480/);
});
test("성균관대 로컬 HTTP와 원격 HTTP를 Kafka로 표시하지 않는다",()=>{
  const req={id:1,kind:"http_request",data:{method:"POST",url:"http://127.0.0.1:9001/message:send"}};
  assert.ok(isWireEvent(req));
  assert.equal(describeTransfer(req,[req]).channel,"로컬 HTTP");
  req.data.url="https://example.org/message:send";
  assert.equal(describeTransfer(req,[req]).channel,"HTTP");
});
test("진행 보고 수신자가 Supervisor여도 동작 담당은 Unity다",()=>{
  assert.equal(currentOwner(workflow,[report])[0],"Unity 트윈");
  const transfer=describeTransfer(report,[report]);
  assert.equal(transfer.channel,"Kafka");
  assert.equal(transfer.topic,"reply");
  assert.match(transfer.payload,/31%.*3\/9/);
});
test("승인 전 작업자와 모의 실행기를 구분하고 중지와 종료를 반영한다",()=>{
  assert.equal(currentOwner(workflow,[{...report,data:{phase:"waiting_approval"}}])[0],"UNIST 작업자");
  assert.equal(currentOwner(workflow,[{...report,data:{...report.data,executor:"fake_unity"}}])[0],"TCP 모의 실행기");
  assert.match(currentOwner(workflow,[report,{kind:"cancel_requested"}])[1],/중지 요청/);
  assert.equal(currentOwner({...workflow,status:"failed"},[report])[0],"작업 종료");
});
test("정지 미확인을 완료로 바꾸지 않는다",()=>{
  const e={id:4,kind:"kafka_reply",data:{body:{task:{artifacts:[{name:"task_result",parts:[{data:{stop_confirmed:false}}]}]}}}};
  assert.match(describeTransfer(e,[report,e]).payload,/정지 미확인/);
});
test("작업실 한 지시의 복수 호출과 6단계 세션을 분리한다",()=>{
  const row=id=>({global_task_id:id,request:{thread_id:"same"}});
  const action={session:"same",number:1,text:"슬롯 세 개"};
  const groups=env.chatGroups([row("b"),row("a"),row("c")],{c:{step:1}},{a:action,b:action});
  assert.equal(groups.size,2);
  assert.deepEqual(Array.from(groups.get("work:same"),x=>x.row.global_task_id),["a","b"]);
  assert.equal(groups.get("client:same")[0].row.global_task_id,"c");
});

test("실시간 경로는 완료된 과거 작업과 폴링 요청을 제외하고 현재 기관을 가리킨다", () => {
  const snap = {workflows:[{global_task_id:"A",status:"working"},{global_task_id:"B",status:"completed"}],events:[]};
  const emit = (kind, source, target, global_task_id = "A", method = "POST") => {
    snap.events.push({id:snap.events.length+1,kind,source,target,global_task_id,data:{method}});
  };
  emit("kafka_reply","cau_process","supervisor","B");
  assert.equal(env.liveTransfer(snap,1),null);
  emit("http_request","supervisor","skku_robot");
  emit("http_request","supervisor","skku_robot","A","GET");
  assert.equal(env.liveTransfer(snap,1).id,"skku_robot");
  assert.equal(env.liveTransfer(snap,3).direction,"request");
  emit("http_response","skku_robot","supervisor");
  assert.equal(env.liveTransfer(snap,3).direction,"response");
  snap.workflows[0].status="completed";
  assert.equal(env.liveTransfer(snap,4),null);
});

test("Kafka 진행 보고와 통신 오류가 끝나면 강조선을 해제한다", () => {
  const row = {global_task_id:"C", status:"working"};
  const event = {global_task_id:"C", source:"supervisor", target:"unist_task", kind:"kafka_request",id:1};
  const snap = {workflows:[row], events:[event]};
  assert.equal(env.liveTransfer(snap,0).direction,"request");
  snap.events.push({...event,id:2,kind:"task_progress",source:event.target,target:event.source});
  assert.equal(env.liveTransfer(snap,1).direction,"response");
  assert.equal(env.liveTransfer(snap,2).direction,"request");
  row.status = "failed";
  snap.events.push({...event,id:3,kind:"delegation_failed"});
  assert.equal(env.liveTransfer(snap,2).direction,"error");
  assert.equal(env.liveTransfer(snap,3),null);
});
