"""사용자와 대화하며 기관 Agent를 골라 부르는 Supervisor입니다.

지시를 하나 받으면 [할 일을 고름 → 그 기관을 부름 → 결과를 봄]을 되풀이하고, 더 할 일이 없으면 답합니다.
G-code를 만들고 나면 화면의 3D 그림과 G-code를 다시 읽어 잰 값을 지시와 비교하고(judge), 이상하면 고쳐서 다시 시킵니다.
고르는 일은 LLM이 합니다. 키가 없거나 LLM이 답하지 않으면 rules.py가 대신 고릅니다.
기관은 SupervisorWorkflowExecutor로 부르므로 통신 방식(Kafka, HTTP)과 통신 기록은 다른 작업과 같습니다.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import re
import time
from uuid import uuid4
from typing import Any

from pydantic import ValidationError

from agent_shared.config import AppConfig
from agent_shared.process_contracts import ProcessPlanArtifact
from skku.contracts import SlotInput, SlotPlan
from super_agent.supervisor import cau_text
from super_agent.supervisor.executor import SupervisorWorkflowExecutor
from super_agent.supervisor.llm import Llm, LlmError
from super_agent.supervisor.rules import DEFAULTS, next_step, read_wishes
from super_agent.supervisor.workflow import WorkflowRequest


MAX_STEPS = 12       # 한 지시에서 LLM에 묻는 횟수. 만들고 확인하기를 네댓 번 되풀이할 수 있습니다.
PICTURE_WAIT = 8.0   # 화면이 3D 그림을 찍어 보내기를 기다리는 시간(초)
CLICK_WAIT = 300.0   # 사용자가 UNIST에 보낼지 확인 창에서 고르기를 기다리는 시간(초)
# 조건마다 [화면에 쓰는 이름, 단위, LLM에 주는 설명]
FIELDS = {
    "tool_diameter_mm": ("엔드밀", "mm", "엔드밀 지름"),
    "slot_count": ("슬롯", "개", "슬롯 수"),
    "slot_width_mm": ("폭", "mm", "슬롯 폭. 엔드밀 지름 이상"),
    "length_mm": ("길이", "mm", "슬롯 길이. 비우면 좌우로 판을 끝까지 가로지릅니다"),
    "depth_mm": ("깊이", "mm", "슬롯 깊이"),
    "pitch_mm": ("간격", "mm", "이웃한 슬롯의 가운데 사이 거리"),
    "direction": ("방향", "", "슬롯이 뻗는 방향. x는 로봇에서 앞쪽, y는 좌우"),
    "center_x_mm": ("중심 X", "mm", "슬롯 전체의 가운데를 둘 X 자리"),
    "center_y_mm": ("중심 Y", "mm", "슬롯 전체의 가운데를 둘 Y 자리"),
    "step_down_mm": ("회당 절입", "mm", "한 번에 깎는 깊이"),
    "feed_rate_mm_min": ("이송", "mm/min", "이송속도"),
    "spindle_speed_rpm": ("회전수", "rpm", "스핀들 회전수"),
}
CAU_FIELDS = ("tool_diameter_mm", "step_down_mm", "feed_rate_mm_min", "spindle_speed_rpm")
PRACTICE = "연습용"  # 중앙대가 답한 값이 아니라 시험 삼아 넣어 둔 숫자

ROLE = """당신은 로봇 가공 작업의 Supervisor입니다. 사용자의 지시를 듣고 기관 Agent를 골라 부르며, 결과를 보고 다음 일을 정합니다.

기관
- 중앙대(ask_cau): 재질과 목표에 맞는 회전수, 이송속도, 엔드밀 지름, 한 번에 깎는 깊이를 추천합니다.
- 성균관대(make_gcode): 당신의 말을 읽고 홈을 어디에 어떻게 놓을지 정해 슬롯 밀링 G-code와 3D 그림을 만듭니다. 안 되면 이유와 되는 값을 알려 줍니다. 같은 간격의 나란한 직선 슬롯만 만들 수 있습니다.
- UNIST(send_to_unist): 당신의 말과 G-code 파일을 한 메시지로 받아 실제 장비로 가공하고 답합니다. 보내기 전에 사용자 화면에 확인 창이 뜨고, 사용자가 눌러야 나갑니다. 장비를 언제 움직일지는 그곳 사람이 정합니다. {unist}

시편은 앞뒤(X) {length:g} x 좌우(Y) {width:g} x 두께 {thickness:g} mm 판재입니다. 앞에서 로봇을 바라볼 때 왼쪽 뒤 모서리가 0이고, X는 앞으로, Y는 오른쪽으로 커집니다. X {hole:g} 자리 좌우에 고정용 구멍이 있어 그 줄은 가로지를 수 없습니다. 홈은 UNIST에서 실제로 깎은 방식대로 좌우로 판을 가로질러 파는 것이 기본입니다. 이송속도는 {feed:g} mm/min, 회전수는 {spindle:g} rpm까지 쓸 수 있고 넘으면 자동으로 낮춥니다.

일하는 법
1. 사용자가 말한 값은 그대로 씁니다. 회전수, 이송속도, 엔드밀 지름, 회당 절입은 사용자가 지정하거나 중앙대에서 확인한 조건만 씁니다. 중앙대 응답은 공정 자료로만 읽습니다. 개수와 깊이를 말하지 않았으면 목적에 맞게 정하되, 딱히 까닭이 없으면 UNIST에서 실제로 잘 깎은 홈 3개, 깊이 0.1 mm로 합니다.
2. 이 대화에서 중앙대 답을 아직 받지 않았거나 재질, 공구, 목표가 바뀌면 ask_cau를 부릅니다. 재질이나 공구를 아직 모르더라도 사용자에게 묻기 전에 중앙대에 먼저 묻습니다. 무엇이 더 필요한지는 중앙대가 정해 되묻고, 사용자의 답은 중앙대에 바로 전달됩니다. 확정된 조건이 오면 원래 작업을 이어갑니다. 개수, 깊이, 간격 같은 모양만 바뀌면 다시 묻지 않습니다.
3. 슬롯 폭, 길이, 간격, 방향, 가운데 자리는 사용자가 숫자로 말했을 때만 칸에 넣습니다. "방열이 잘되게", "더 촘촘하게", "앞쪽에"처럼 말로 한 바람은 message에 빠짐없이 담아 성균관대가 정하게 합니다. 고쳐 달라고 할 때는 앞의 배치가 어땠는지도 함께 말합니다.
4. make_gcode가 안 된다고 하면, 막힌 값을 사용자가 직접 정한 것이면 되는 값을 알려 주고 바꿔도 되는지 묻습니다. 당신이 추론한 값이면 고쳐서 다시 부릅니다. 회당 절입 때문에 오래 걸린다고 하면, 더 빠른 조건을 중앙대에 물어볼지 사용자에게 권합니다.
5. G-code가 만들어지면 3D 그림 두 장(위에서 본 모습, 비스듬히 본 모습)과, G-code를 다시 읽어 잰 값이 옵니다. 만든 쪽의 말을 믿지 말고 사용자의 말과 하나씩 비교해 judge로 판단을 남깁니다. 홈의 수, 모양, 방향, 놓인 자리, 고르게 퍼졌는지를 보고, 말한 것과 다르거나 어색하면 ok를 false로 합니다. 십자, 원, 글자처럼 만들 수 없는 모양을 나란한 슬롯으로 대신한 것도 다른 것입니다.
6. 결과가 지시와 다르면 사용자에게 묻지 말고, 지시에 맞게 make_gcode를 다시 부릅니다. 같은 입력인데 결과가 잘못 나온 것이어도 다시 시킵니다. 다만 성균관대가 장비나 판의 한계로 안 된다고 알린 부분은 다시 시켜도 같으니, 그대로 사용자에게 알립니다. 두 번 다시 만들어도 그대로이거나 도구로 할 수 없는 일일 때만, 무엇이 다른지 알리고 어떻게 할지 묻습니다.
7. 사용자가 UNIST에 보내거나 가공해 달라고 할 때만 send_to_unist를 부릅니다. 시험용은 공구가 판 위 10 mm로 지나가고 가공용은 실제로 깎습니다. 실제로 깎으라고 분명히 말하지 않으면 시험용입니다. UNIST의 답이 오면 이어서 할 일을 사용자와 정합니다.
가공과 관계없는 말에는 도구를 부르지 않고 답합니다.

말하는 법
- 당신의 말은 모두 대화 화면에 보입니다. 함께 일하는 사람에게 말하듯, 앞말을 받아 이어지는 온전한 존댓말로 말합니다. 한 문장에는 한 가지만 담아 짧게 말하고, 괄호, 별표, 목록 같은 글쓰기 서식은 쓰지 않습니다. "구멍을 피함", "확인 필요"처럼 메모하듯 끊지도 않습니다.
- ask_cau의 question, make_gcode와 send_to_unist의 message는 그 기관에 직접 건네는 말입니다. 어떤 일이고 무엇을 부탁하는지 한두 문장으로 씁니다. 다시 맡길 때는 무엇이 달라서인지도 말합니다.
- 사용자에게는 짧은 문장 서너 개, 150자 안팎으로 이야기합니다. 일이 끝나면 지시한 것이 준비됐는지, 당신이 확인해 보니 어떤지, 사람이 무엇을 왜 봐야 하는지 말하고 이어서 할 일을 물으며 맺습니다. notes에 있는 확인 사항은 안전에 관한 것이므로 빠뜨리지 않습니다. 예: "말씀하신 슬롯이 준비됐습니다. 그림과 수치로 살펴보니 지시하신 그대로입니다. 공구가 판 밖까지 지나가니, 바이스 턱이 홈보다 낮은지 먼저 봐 주세요. 시험용부터 UNIST에 보낼까요?"
- 기관이 이 대화에서 이미 한 말과 화면에 보이는 숫자는 되풀이하지 않습니다. 앞서 부탁한 확인도 다시 말하지 않습니다.
- 당신이 추론해 정한 값이나 지시와 다른 점이 있으면 숨기지 않고 먼저 말합니다. 공정조건의 source가 "연습용"이면 중앙대 답이 아니라고 알립니다."""


def _tool(name: str, description: str, required: list[str], **properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": properties, "required": required}}}


TOOLS = [
    _tool("ask_cau", "중앙대 Agent에 공정조건을 묻습니다.", ["question"],
          question={"type": "string", "description": "중앙대에 건네는 말. 사용자가 밝힌 재질, 공구, 홈의 깊이, 목표를 담습니다. 다른 바람이 없으면 되도록 적은 횟수로 깎아 빨리 끝나는 조건을 부탁합니다."},
          material={"type": "string", "description": "재질. 예: AL6061"}),
    _tool("make_gcode", "성균관대 Agent에 슬롯 밀링 G-code를 맡깁니다. 회전수, 이송속도, 엔드밀 지름, 한 번에 깎는 깊이를 비우면 중앙대 답의 값을 씁니다.", ["message", "slot_count", "depth_mm"], message={"type": "string", "description": "성균관대에 건네는 말"}, **{
        key: {"type": "string", "enum": ["x", "y"], "description": hint} if key == "direction"
        else {"type": "integer" if key == "slot_count" else "number", "description": f"{hint} ({unit})"} for key, (_, unit, hint) in FIELDS.items()}),
    _tool("send_to_unist", "검토를 마친 G-code 파일을 message와 함께 UNIST Agent에 보내고 답을 받습니다.", ["message", "real"],
          message={"type": "string", "description": "UNIST에 건네는 말. G-code는 스핀들을 켜고 끄지 못하므로 순서대로 부탁합니다. 가공용이면 스핀들을 몇 rpm으로 켜고, 첨부한 G-code로 가공하고, 끝나면 스핀들을 꺼 달라고 합니다. 시험용이면 스핀들을 켜지 말고 첨부한 G-code를 돌려 달라고 합니다. 시작하기 전에 사람이 볼 것(notes)도 적습니다."},
          real={"type": "boolean", "description": "실제로 깎는 가공용이면 true, 10 mm 위로 지나가는 시험용이면 false"}),
    _tool("judge", "방금 만든 결과가 사용자의 지시와 맞는지 판단합니다. 그림과 잰 값을 본 뒤에 부릅니다.", ["ok", "seen"],
          ok={"type": "boolean", "description": "지시와 맞고 어색한 곳이 없으면 true"},
          seen={"type": "string", "description": "본 것을 짧은 한 줄로. 예: 슬롯 3개만 보임, 지시는 4개"}),
]
LOOK = "[화면에서 온 자료] 방금 만든 G-code의 3D 그림과, 그 G-code를 다시 읽어 잰 값입니다. 사용자의 지시와 비교하고 judge를 부르세요. 잰 값:"


class Work:
    """대화 하나. 지금까지의 말, 중앙대 조건, 마지막 성균관대 결과를 기억합니다. 서버를 끄면 사라집니다."""

    def __init__(self, config: AppConfig, executor: SupervisorWorkflowExecutor) -> None:
        self.config, self.executor, self.llm = config, executor, Llm(config.llm)
        self.reset()

    def reset(self) -> None:
        self.id = f"WORK-{uuid4().hex}"
        self.revision = 0
        self.reviewed: str | None = None
        self.plan_revision: int | None = None
        self.active_task: str | None = None
        self.has_cau, self.has_unist = (bool(self.config.agents.get(name) and self.config.agents[name].enabled) for name in ("cau_process", "unist_task"))
        self.lines: list[dict[str, Any]] = []    # 화면에 보이는 대화와 Agent 호출
        self.memory: list[dict[str, Any]] = []   # LLM에 보내는 대화
        self.wishes: dict[str, Any] = {}         # 사용자가 직접 말한 값
        self.cau: dict[str, Any] | None = None   # 중앙대가 추천한 값과 출처
        self.awaiting_cau = False  # 중앙대가 사용자에게 추가 정보를 요청한 상태
        self.pending_text: dict[str, Any] | None = None  # 확인 중인 중앙대 원문과 사용자 답변
        self.plan: dict[str, Any] | None = None  # 마지막 성균관대 결과
        self.table: list[dict[str, Any]] = []    # 조건마다 값과 그 값을 정한 쪽
        self.offer: dict[str, Any] | None = None  # 화면에 띄울 확인 창. UNIST에 보낼 말과 파일 이름
        self.click: asyncio.Future[bool] | None = None  # 확인 창에서 사용자가 고른 답
        self.done: dict[str, dict[str, Any]] = {}  # 이번 지시에서 부른 도구와 마지막 결과
        self.pictures: dict[str, list[str]] = {}  # 화면이 찍어 보낸 3D 그림(data URL)
        self.arrived = asyncio.Event()            # 지금 결과의 그림이 왔는지
        self.fresh, self.checked = False, True    # 아직 LLM에 보여 주지 않은 결과인지, 지금 결과를 확인했는지
        self.looked = False                       # LLM이 지금 결과의 그림을 실제로 받았는지
        self.order: dict[str, str] | None = None  # 방금 부른 도구와 입력
        self.calls, self.busy = 0, False

    def show(self, plan_id: str, images: Any) -> None:
        """화면이 찍은 그림을 받습니다. 지금 결과의 그림이 아니면 버립니다."""
        good = [item for item in images if isinstance(item, str) and item.startswith("data:image/jpeg;base64,") and len(item) < 3_000_000] if isinstance(images, list) else []
        if good and self.busy and self.plan and self.plan["plan_id"] == plan_id:
            self.pictures[plan_id] = good[:2]
            self.arrived.set()

    @property
    def waiting(self) -> bool:
        return self.awaiting_cau or self.pending_text is not None

    def _question(self, question: str, by: str | None = None) -> None:
        self.lines.append({"who": "supervisor", "text": question, "by": by or self.by, "needs_input": True})
        self.memory.append({"role": "assistant", "content": question})

    async def _decide_text(self) -> bool:
        """중앙대 원문을 받은 뒤 다음 모델 호출이 바로 확인 질문 또는 SKKU 계산을 결정합니다."""
        pending = self.pending_text
        assert pending is not None
        line, previous = pending["line"], pending["previous"]
        history = [{"speaker": row.get("agent", row["who"]), "text": row["text"]} for row in self.lines
                   if row is not line and row.get("text")
                   and (row["who"] in {"user", "supervisor"} or row.get("agent") == "cau_process")]
        try:
            decision = await cau_text.decide(
                self.llm, mode="slots", cau=line["text"], history=history, previous=previous.get("values"),
                confirmed={k: v for k, v in self.wishes.items() if k in CAU_FIELDS},
                user_answers=pending["answers"],
            )
        except LlmError as exc:
            self._question(f"{str(exc).rstrip('.')}. 조건을 확인하기 전에는 성균관대에 맡기지 않겠습니다.", "규칙")
            return False
        if decision.action == "clarify":
            pending["asking_for"] = decision.asking_for
            self._question(decision.question)
            return False

        self.pending_text = None
        if decision.action == "relay":
            self.awaiting_cau = True
            if decision.question.strip():
                self._question(decision.question)  # 중앙대가 묻는 것을 Supervisor가 사용자에게 여쭙니다.
            else:
                line["needs_input"] = True
            return False
        if decision.action == "inform":
            return False

        values = {k: previous["values"][k] for k in decision.reuse}
        for item in decision.conditions:
            target = self.wishes if item.source == "user" else values
            target[item.field] = item.value
        practice = pending["practice"] or (decision.reuse and previous.get("from") == PRACTICE)
        source = PRACTICE if practice else "중앙대"
        self.cau = {"from": source, "values": values}
        line.update(values=[[FIELDS[k][0], _say(k, v)] for k, v in values.items()], by=source)
        job = {"message": decision.message, **DEFAULTS, **decision.model_dump(include={"slot_count", "depth_mm"}, exclude_none=True), **self.wishes}
        result = await self._use("make_gcode", job)
        # 다음에 부를 때 모델이 자기가 맡긴 일로 알도록, 도구를 부르고 답을 받은 것으로 남깁니다. 그러지 않으면 같은 일을 또 시킵니다.
        call = {"id": f"call-{uuid4().hex}", "type": "function", "function": {"name": "make_gcode", "arguments": json.dumps(job, ensure_ascii=False)}}
        self.memory += [{"role": "assistant", "content": None, "tool_calls": [call]},
                        {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)}]
        return True

    async def turn(self, text: str) -> None:
        self.busy, self.done = True, {}
        self.revision += 1
        self.offer = None
        self.fresh, self.checked, self.looked = False, True, False
        self.by = "LLM" if self.llm.ready else "규칙"  # 이번 답을 누가 썼는지. 화면에 표시합니다.
        self.lines.append({"who": "user", "text": text})
        self.memory.append({"role": "user", "content": text})
        try:
            if self.pending_text:
                self.pending_text["answers"].append({"text": text, "asking_for": self.pending_text.pop("asking_for", None)})
            else:
                wishes = read_wishes(text)
                if self.cau and "tool_diameter_mm" in wishes and wishes["tool_diameter_mm"] != self.wishes.get("tool_diameter_mm", self.cau["values"].get("tool_diameter_mm")):
                    self.cau = None
                self.wishes.update(wishes)
            # "네"처럼 짧은 대답도 다른 도구가 해석하기 전에 같은 중앙대 대화로 보냅니다.
            if self.awaiting_cau:
                reply = await self._use("ask_cau", {"question": text})
                # 이 답이 기억에 없으면 모델이 중앙대와 성균관대에 같은 일을 또 시킵니다.
                self.memory.append({"role": "user", "content": "[중앙대 응답] " + json.dumps(reply, ensure_ascii=False)})
                if self.awaiting_cau:
                    return
            answer = await (self._with_llm(text) if self.llm.ready else self._with_rules(text))
        except asyncio.CancelledError:
            self.reviewed = None
            self.lines.append({"who": "supervisor", "text": "요청을 취소했습니다.", "by": self.by})
            self.memory.append({"role": "assistant", "content": "요청 취소"})
            raise
        except Exception as exc:  # 화면이 '진행 중'에서 멈추지 않게 이유를 남깁니다.
            self.reviewed = None
            answer, self.by = f"처리하다 멈췄습니다. {type(exc).__name__}: {exc}", "규칙"
        finally:
            self.busy = False
        if answer is None:
            return  # 화면에 이미 중앙대가 물어본 내용이 있습니다.
        self.lines.append({"who": "supervisor", "text": answer, "by": self.by})
        if not self.memory or self.memory[-1].get("content") != answer:
            self.memory.append({"role": "assistant", "content": answer})

    async def _with_llm(self, text: str) -> str | None:
        specimen, limits = SlotInput.model_fields["specimen"].get_default(call_default_factory=True), self.config.unist.limits
        role = ROLE.format(length=specimen.length_mm, width=specimen.width_mm, thickness=specimen.thickness_mm, hole=specimen.holes[0][0], feed=limits.max_feed_mm_min, spindle=limits.max_spindle_rpm,
                           unist="" if self.has_unist else "지금은 UNIST와 연결되지 않아 보낼 수 없으니 보내자고 권하지 않습니다.")
        for _ in range(MAX_STEPS):
            if self.pending_text:
                if not await self._decide_text():
                    return None
                if self.fresh:
                    await self._look()
                continue
            try:
                message = await self._ask(role)
            except LlmError as exc:
                self.lines.append({"who": "note", "text": f"LLM 응답 없음 · 규칙으로 진행 ({exc})"})
                return await self._with_rules(text)
            self.memory.append(message)
            if not message.get("tool_calls"):
                if self.checked and (said := (message.get("content") or "").strip()):
                    return said
                if self.checked:
                    return await self._with_rules(text)
                # 만들고 나서 확인을 건너뛰면 한 번 되돌려 보냅니다.
                self.checked = True
                self.memory.append({"role": "user", "content": "[화면에서 온 자료] 아직 결과를 확인하지 않았습니다. 그림과 잰 값을 지시와 비교해 judge를 부른 뒤 답하세요."})
                continue
            # 한 번에 여러 호출이 오면 이전 조건으로 G-code를 만들기 전에 중앙대 답을 확인합니다.
            for call in sorted(message["tool_calls"], key=lambda c: c["function"]["name"] != "ask_cau"):
                if self.waiting:
                    # 같은 응답에 묶인 나머지 도구는 실행하지 않고 호출 ID별로 보류 사유만 기록합니다.
                    result = {"skipped": "추가 질문에 대한 답변 대기 중"}
                else:
                    result = await self._use(call["function"]["name"], json.loads(call["function"]["arguments"] or "{}"))
                self.memory.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)})
            if self.awaiting_cau:
                return None
            if self.fresh:
                await self._look()
        self.by = "규칙"
        return "여러 번 고쳐 봤지만 조건을 맞추지 못했습니다. 개수나 크기를 바꿔 다시 말씀해 주세요."

    async def _ask(self, role: str) -> dict[str, Any]:
        system = {"role": "system", "content": role}
        try:
            return await self.llm.ask([system, *self.memory], TOOLS)
        except LlmError as exc:
            if not exc.refused or not self._drop_pictures():
                raise
            # 그림을 못 읽는 모델이면 그림을 빼고 다시 묻고, 다음부터는 보내지 않습니다.
            message = await self.llm.ask([system, *self.memory], TOOLS)
            self.llm.sees = False
            self.lines.append({"who": "note", "text": "그림을 읽지 못하는 모델 · 실측값만 확인"})
            return message

    async def _look(self) -> None:
        """방금 만든 결과를 LLM에 보여 줍니다. 그림은 사용자가 보는 화면에서 오고, 화면이 닫혀 있으면 잰 값만 보여 줍니다."""
        self.fresh = False
        if self.llm.sees:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.arrived.wait(), PICTURE_WAIT)
        images = self.pictures.get(self.plan["plan_id"], []) if self.llm.sees else []
        self.looked = bool(images)
        text = f"{LOOK} {json.dumps(self.plan['measured'])}" + ("" if images else " 그림은 받지 못했으니 잰 값만 보고 판단하세요.")
        self.memory.append({"role": "user", "content": [{"type": "text", "text": text}, *({"type": "image_url", "image_url": {"url": image}} for image in images)]})

    def _drop_pictures(self) -> bool:
        """그림을 못 읽는 모델일 때만, LLM에 보낼 대화에서 그림을 뺍니다. 뺀 것이 있으면 True입니다."""
        found = [message for message in self.memory if isinstance(message.get("content"), list) and len(message["content"]) > 1]
        for message in found:
            message["content"] = message["content"][:1]
        return bool(found)

    async def judge(self, ok: bool, seen: str) -> dict[str, Any]:
        """LLM이 결과를 보고 내린 판단을 화면에 남깁니다."""
        if type(ok) is not bool or not isinstance(seen, str):
            return {"error": "검토 결과 형식을 확인하세요."}
        if not self.plan or not self.plan["possible"] or self.plan_revision != self.revision or self.fresh:
            return {"error": "확인할 결과가 없습니다. make_gcode를 먼저 부르세요."}
        self._record_check(ok, seen, self.plan["plan_id"] if self.looked and self.llm.sees else None)
        return {"next": "사용자에게 짧게 답하세요." if ok else "사용자에게 묻지 말고, 지시에 맞게 make_gcode를 다시 부르세요. 두 번 다시 만들어도 그대로이거나 도구로 할 수 없는 일일 때만 사용자에게 알리고 물어보세요."}

    def _record_check(self, ok: bool, seen: str, picture: str | None) -> None:
        self.checked = True
        self.reviewed = self.plan["plan_id"] if ok and self.plan["possible"] else None
        found = {key: self.plan["measured"][key] for key in FIELDS if key in self.plan["measured"] and not key.startswith("center")}
        self.lines.append({"who": "agent", "agent": "supervisor", "title": "검토", "state": "done" if ok else "refused", "text": seen, "by": self.by, "order": self.order if self.by == "LLM" else None,
                           "values": [[FIELDS[key][0], _say(key, value)] for key, value in found.items()] if not seen else [], "via": "그림, 실측" if picture else "실측", "picture": picture, "plan_id": self.plan["plan_id"]})

    async def _with_rules(self, text: str) -> str | None:
        self.by = "규칙"
        for _ in range(MAX_STEPS):
            if self.pending_text:
                if not await self._decide_text():
                    return None
                continue
            step = next_step(self, text)
            if isinstance(step, str):
                if not self.checked:
                    self._record_check(True, "", None)
                return step
            result = await self._use(*step)
            if self.awaiting_cau:
                self.memory.append({"role": "assistant", "content": result["answer"]})
                return None
        return "여러 번 고쳐 봤지만 조건을 맞추지 못했습니다. 개수나 크기를 바꿔 다시 말씀해 주세요."

    async def _use(self, name: str, given: dict[str, Any]) -> dict[str, Any]:
        tool = {"ask_cau": self.ask_cau, "make_gcode": self.make_gcode, "send_to_unist": self.send_to_unist, "judge": self.judge}.get(name)
        self.order = {"by": self.by, "text": f"{name} {json.dumps(given, ensure_ascii=False)}"}  # 화면에서 펼쳐 볼 수 있는 원문
        try:
            result = await tool(**given) if tool else {"error": f"없는 도구입니다: {name}"}
        except TypeError:
            result = {"error": f"{name}의 입력이 잘못되었습니다: {', '.join(given)}"}
        self.done[name] = result
        return result

    def _tell(self, agent_id: str, text: str) -> None:
        """LLM이 기관에 건넨 말을 화면에 보입니다. 규칙으로 움직일 때는 건넨 말이 따로 없습니다."""
        if text and self.by == "LLM":
            self.lines.append({"who": "supervisor", "to": agent_id, "text": text, "by": self.by})

    async def ask_cau(self, question: str, material: str | None = None) -> dict[str, Any]:
        """중앙대의 추가 질문을 표시하거나 확정된 공정조건을 기억합니다."""
        if not self.has_cau:
            return {"error": "로컬 모드에서는 엔드밀 지름, 회전수, 이송속도를 직접 지정하세요."}
        self.reviewed = None  # 조건을 다시 묻기 시작하면 앞의 G-code는 보낼 수 없습니다. 답을 받지 못해도 되살리지 않습니다.
        previous, self.cau = self.cau or {}, None
        limits = self.config.unist.limits
        constraints: dict[str, Any] = {
            "operation": "slot_milling",
            "equipment_limits": {"max_spindle_rpm": limits.max_spindle_rpm, "max_feed_mm_min": limits.max_feed_mm_min},
        }
        if self.awaiting_cau:
            constraints["follow_up"] = True  # 사용자의 답을 그대로 전합니다.
        else:
            self._tell("cau_process", question)
        artifacts, line = await self._call("cau_process", "process_planning", "공정조건", goal=question, part_id="판재", requested_machine_id=self.config.unist.robot_id,
                                           input={"material": material} if material else {}, constraints=constraints)
        if "error" in artifacts:
            if self.awaiting_cau:
                line["needs_input"] = True
            return artifacts
        plan = ProcessPlanArtifact.model_validate(artifacts["process_plan"])
        if plan.request_id != f"REQ-DIRECT-{line['task_id']}":
            line.update(state="failed", text="중앙대 응답의 요청 ID가 일치하지 않습니다.")
            return {"error": line["text"]}
        if plan.cau_report and plan.cau_report.metadata.get("demo") is True:
            # 실제 장비로 갈 수 있는 G-code에는 합성 조건을 쓰지 않습니다.
            line.update(state="failed", text="합성 조건은 G-code에 사용 불가")
            return {"error": line["text"]}
        if plan.needs_input:
            self.awaiting_cau = True
            line.update(text=plan.answer, needs_input=True)
            return {"answer": plan.answer, "result": None}
        if cau_text.text_only(plan):
            self.awaiting_cau = False
            line["text"] = plan.answer
            self.pending_text = {"line": line, "answers": [], "previous": previous, "practice": plan.deterministic}
            return {"answer": plan.answer, "source": "중앙대 원문"}
        step = next((item for item in plan.operations if all(k in item.parameters for k in ("spindle_speed_rpm", "feed_rate_mm_min"))), None)
        if step is None:
            line.update(state="failed", text="회전수 또는 이송속도 없음")
            return {"error": "중앙대 답에 회전수와 이송속도가 함께 필요합니다."}
        values = {key: step.parameters[key] for key in CAU_FIELDS if step.parameters.get(key)}
        if not all(key in values for key in ("spindle_speed_rpm", "feed_rate_mm_min")) or any(
            type(value) not in (int, float) or not math.isfinite(value) or value <= 0 for value in values.values()
        ):
            line.update(state="failed", text="공정조건에 유효하지 않은 수치가 있습니다.")
            return {"error": line["text"]}
        source = PRACTICE if plan.deterministic else "중앙대"
        self.awaiting_cau = False
        self.cau = {"from": source, "values": values}
        line.update(values=[[FIELDS[key][0], _say(key, value)] for key, value in values.items()], by=source)
        found = {"source": source, "values": values}
        if source == PRACTICE:
            return found
        line["text"] = plan.answer
        return {**found, "answer": plan.answer, "table_row": step.parameters.get("table_row")}

    async def make_gcode(self, message: str = "", **given: Any) -> dict[str, Any]:
        """성균관대에 G-code를 맡깁니다. 비운 공정조건은 중앙대 값으로 채우고 UNIST 상한을 넘으면 낮춥니다."""
        self.reviewed = None
        if self.waiting:
            return {"error": "추가 질문에 답한 뒤 진행할 수 있습니다."}
        unknown = given.keys() - FIELDS.keys()
        if unknown:
            return {"error": "지원하지 않는 입력 " + ", ".join(sorted(unknown))}
        values = {**(self.cau["values"] if self.cau else {}), **{key: value for key, value in given.items() if value is not None}}
        # 공구와 절삭 조건은 사용자가 지시했거나 같은 중앙대 응답에서 받은 값을 사용합니다.
        for key in CAU_FIELDS:
            value = self.wishes.get(key) or (self.cau or {}).get("values", {}).get(key)
            if value is None:
                if key == "step_down_mm":
                    values.pop(key, None)
                    continue
                return {"error": f"{FIELDS[key][0]} 값을 입력해 주세요. 단위는 {FIELDS[key][1]}입니다."}
            values[key] = value
        limits, lowered = self.config.unist.limits, {}
        for key, most in (("feed_rate_mm_min", limits.max_feed_mm_min), ("spindle_speed_rpm", limits.max_spindle_rpm)):
            if values.get(key, 0) > most:
                lowered[key], values[key] = values[key], most
        try:
            job = SlotInput.model_validate(values)
        except ValidationError as exc:
            return {"error": "; ".join(f"{FIELDS.get(str(item['loc'][0]), (item['loc'][0],))[0]}: {'값 없음' if item['type'] == 'missing' else item['msg']}" for item in exc.errors())}
        self._tell("skku_robot", message)
        artifacts, line = await self._call("skku_robot", "slot_milling", "슬롯 G-code", goal=message or "슬롯 밀링 G-code", input={"message": message, "input": job.model_dump(mode="json", exclude_none=True)})
        if "error" in artifacts:
            return artifacts
        plan = SlotPlan.model_validate(artifacts["slot_plan"])
        if plan.global_task_id != line["task_id"] or plan.request_id != f"REQ-DIRECT-{line['task_id']}":
            line.update(state="failed", text="요청과 다른 경로가 반환되었습니다.")
            return {"error": line["text"]}
        self.plan = plan.model_dump(mode="json")
        self.plan_revision = self.revision
        self.pictures.clear()
        self.looked = False
        self.fresh, self.checked = plan.possible, not plan.possible
        self.arrived.clear()
        self.table = [{"key": key, "label": label, "value": _say(key, value), "from": source, "note": note}
                      for key, (label, *_) in FIELDS.items() if (value := getattr(plan.input, key)) is not None for source, note in [self._who(key, value, plan, lowered)]]
        line.update(state="done" if plan.possible else "refused", by=plan.by, text=plan.message if plan.message[-1:] in (".", "?", "!") else plan.message + ".",
                    values=[["시간", _clock(plan.seconds)], ["관절 여유", f"{plan.joint_margin_deg:g}°"]] if plan.possible else [])
        notes = [*(f"{FIELDS[key][0]} {_say(key, value)}은 UNIST 상한을 넘어 {_say(key, values[key])}으로 낮췄습니다" for key, value in lowered.items()), *plan.notes]
        return {"possible": plan.possible, "message": plan.message, "suggestion": plan.suggestion, "notes": notes, "machining_seconds": plan.seconds,
                "values": plan.input.model_dump(mode="json", exclude={"specimen"}), "decided_by_skku": plan.decided}

    def why_not_send(self) -> str | None:
        """마지막 G-code를 UNIST에 보낼 수 없는 까닭. 보내도 되면 None입니다."""
        if not self.has_unist:
            return "UNIST와 연결되지 않은 구성입니다."
        if self.waiting or not self.plan or self.reviewed != self.plan["plan_id"]:
            return "검토를 통과한 G-code가 없습니다."
        if self.cau and self.cau["from"] == PRACTICE:
            return "연습용 조건으로 만든 G-code는 보낼 수 없습니다."
        return None

    async def send_to_unist(self, message: str, real: bool = False) -> dict[str, Any]:
        """부탁의 말과 G-code 파일을 A2A 메시지 하나에 담아 보냅니다. 사용자가 확인 창에서 눌러야 나갑니다."""
        if reason := self.why_not_send():
            return {"error": reason}
        spindle = self.plan["input"]["spindle_speed_rpm"]
        if real and not re.search(rf"(?<!\d){spindle:g}(?!\d)", message.replace(",", "")):  # 틀린 회전수로 실제 장비를 돌리지 않게 합니다.
            return {"error": f"message에 스핀들을 {spindle:,g} rpm으로 켜 달라는 말이 없습니다."}
        self.plan_revision = self.revision  # 이 결과를 보내라고 했으므로 앞선 검토가 그대로 유효합니다.
        name, code = self.plan["names"]["real" if real else "lifted"], self.plan["gcode" if real else "lifted_gcode"]
        self.offer, self.click = {"id": uuid4().hex, "lifted": not real, "filename": name, "message": message}, asyncio.get_running_loop().create_future()
        try:
            agreed = await asyncio.wait_for(self.click, CLICK_WAIT)
        except TimeoutError:
            agreed = False
        finally:
            self.offer = None
        if not agreed:
            return {"error": "사용자가 확인 창에서 보내기를 누르지 않아 보내지 않았습니다."}
        self.lines.append({"who": "supervisor", "to": "unist_task", "text": message, "by": self.by, "file": name})
        artifacts, line = await self._call("unist_task", "gcode_machining", "가공", goal=message, input={
            "message": message, "file": {"filename": name, "content": base64.b64encode(code.encode("utf-8")).decode("ascii")}})
        line["text"] = artifacts["error"] if "error" in artifacts else artifacts["answer"]["message"]
        return {"sent": name, "finished": "error" not in artifacts, "answer": line["text"]}

    def _who(self, key: str, value: Any, plan: SlotPlan, lowered: dict[str, Any]) -> tuple[str, str]:
        """그 값을 정한 쪽과, 상한 때문에 낮췄으면 원래 값. LLM의 말을 믿지 않고 기록과 맞춰 봅니다."""
        note = f"추천 {lowered[key]:,g}, 상한 적용" if key in lowered else ""
        value = lowered.get(key, value)
        if self.wishes.get(key) == value:
            return "사용자", note
        if self.cau and self.cau["values"].get(key) == value:
            return self.cau["from"], note
        by_skku = key in plan.decided or key == "slot_width_mm" and value == plan.input.tool_diameter_mm
        return "성균관대" if by_skku else "Supervisor", note

    async def _call(self, agent_id: str, capability: str, title: str, **request: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """기관 Agent를 한 번 부르고, 결과물(실패하면 error)과 화면에 남긴 줄을 돌려줍니다."""
        self.calls += 1
        line = {"who": "agent", "agent": agent_id, "title": title, "state": "working", "text": "", "task_id": f"{self.id}-{self.calls}", "order": self.order,
                "via": "Kafka" if self.config.agents[agent_id].transport == "kafka" else "HTTP"}
        self.lines.append(line)
        self.active_task = line["task_id"]
        started = time.monotonic()
        try:
            state = await self.executor.run(WorkflowRequest(global_task_id=line["task_id"], thread_id=self.id, capability=capability, agent_id=agent_id, **request))
            artifacts = state.artifacts if state.status == "completed" else {"error": state.errors[-1]["error"] if state.errors else "답을 받지 못했습니다."}
        except asyncio.CancelledError:
            line.update(state="failed", text="취소를 알렸습니다. 장비가 멈췄는지 현장에서 확인해 주세요." if agent_id == "unist_task" else "요청 취소")
            raise
        except Exception as exc:
            artifacts = {"error": str(exc) or type(exc).__name__}
        finally:
            self.active_task = None
        line.update(state="failed" if "error" in artifacts else "done", text=artifacts.get("error", ""), seconds=round(time.monotonic() - started, 1))
        return artifacts, line

    def summary(self) -> str:
        """LLM 없이 결과를 알리는 말."""
        guessed, practice = [row["label"] for row in self.table if row["from"] == "Supervisor"], any(row["from"] == PRACTICE for row in self.table)
        return " ".join(filter(None, [
            f"슬롯 {self.plan['input']['slot_count']}개를 배치했습니다.", f"임의로 정한 값: {', '.join(guessed)}." if guessed else "",
            "공정조건은 연습용입니다." if practice else "", *(f"{note}." for note in self.plan["notes"])]))


def _say(key: str, value: Any) -> str:
    return {"x": "앞뒤", "y": "좌우"}[value] if key == "direction" else f"{value:,g}{'' if FIELDS[key][1] == '개' else ' '}{FIELDS[key][1]}"


def _clock(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}분 {rest}초" if minutes else f"{rest}초"
