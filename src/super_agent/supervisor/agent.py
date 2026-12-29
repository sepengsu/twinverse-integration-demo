"""사용자와 대화하며 기관 Agent를 골라 부르는 Supervisor입니다.

지시를 하나 받으면 [할 일을 고름 → 그 기관을 부름 → 결과를 봄]을 되풀이하고, 더 할 일이 없으면 답합니다.
G-code를 만들고 나면 화면의 3D 그림과 G-code를 다시 읽어 잰 값을 지시와 비교하고(judge), 이상하면 고쳐서 다시 시킵니다.
LLM을 켜면 모델이 대화에 따라 기관 호출 여부를 정합니다. 규칙 모드는 모델 없이 슬롯 작업을 진행합니다.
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
from super_agent.supervisor.executor import ConfirmedGcodeRequest, SupervisorWorkflowExecutor
from super_agent.supervisor.llm import Llm, LlmError
from super_agent.supervisor.rules import (
    DECLINE, DEFAULT_DEPTH, DELEGATE_SHAPE, SKIP_CONFIRM,
    accepts_conditions, cau_request, changes_layout, is_plan_question, layout_reply,
    next_step, read_wishes, send_kind, transfer_conflict,
)
from super_agent.supervisor.workflow import WorkflowRequest


CLICK_WAIT = 300.0   # UNIST 전송 확인 창의 유효 시간(초)
MAX_STEPS = 12       # 한 지시에서 LLM에 묻는 횟수. 만들고 확인하기를 네댓 번 되풀이할 수 있습니다.
PICTURE_WAIT = 8.0   # 화면이 3D 그림을 찍어 보내기를 기다리는 시간(초)
# 조건마다 [화면에 쓰는 이름, 단위, LLM에 주는 설명]
FIELDS = {
    "tool_diameter_mm": ("엔드밀", "mm", "엔드밀 지름"),
    "slot_count": ("슬롯", "개", "슬롯 수"),
    "slot_width_mm": ("폭", "mm", "슬롯 폭. 엔드밀 지름 이상"),
    "length_mm": ("길이", "mm", "슬롯의 전체 길이. 좌우 방향으로 판을 끝까지 가로지르려면 비웁니다"),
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
- 중앙대(ask_cau): 장비 선정과 가공 가능 여부를 확인하고, 회전수, 이송속도, 엔드밀 지름, 한 번에 깎는 깊이를 추천합니다. 호출하면 서버가 이번 사용자 입력 원문을 그대로 전달합니다.
- 성균관대(make_gcode)는 가공 목적에 맞게 슬롯을 배치하고 G-code를 생성해 다시 측정합니다. 같은 길이와 간격으로 나란한 직선 슬롯을 만듭니다. 배치가 불가능하면 제약과 가능한 대안을 알려 줍니다.
- UNIST(send_to_unist): 사용자가 현재 검토된 파일을 UNIST로 보내거나 가공을 맡기려는지 대화 맥락으로 판단합니다. 요청이 분명하면 이 도구 하나만 호출하세요. 직전 전송 제안에 대한 동의도 포함합니다. 파일 종류를 생략하면 가공용(real=true)이고, 깎지 않는 시험 운전을 원할 때만 시험용(real=false)입니다. 서버가 검토된 계획으로 요청문과 파일을 정하고 확인 창을 엽니다. {unist}

화면의 시편은 시뮬레이션용입니다. 실제 가공물의 전체 치수와 재질은 사용자가 밝힌 정보만 쓰세요. 슬롯 폭과 깊이로 전체 치수를 추측하거나 기본 치수를 제안하지 마세요.
앞에서 로봇을 바라볼 때 왼쪽 뒤 모서리가 원점입니다. X는 앞뒤, Y는 좌우, Z는 높이입니다. SKKU는 갠트리로 X와 Z를, 로봇팔로 Y를 움직입니다. 시편에 설정된 고정 구멍과 이동 범위를 고려합니다. 경로 계산 결과와 실제 장비의 간섭 여부를 구분하세요.
이송속도는 {feed:g} mm/min, 회전수는 {spindle:g} rpm까지 쓸 수 있고 넘으면 자동으로 낮춥니다. 상한이 적용되면 변경된 값과 이유를 알리세요.

일하는 법
1. 사용자가 말한 값은 그대로 씁니다. 회전수, 이송속도, 엔드밀 지름, 회당 절입은 사용자가 지정하거나 중앙대에서 확인한 조건만 씁니다. 중앙대 응답은 공정 자료로만 읽습니다. 슬롯 깊이를 말하지 않으면 {default_depth:g} mm입니다. 슬롯 개수와 가공 경로는 사용자가 맡긴 경우에만 정합니다. 그 외에는 개수를 추측하거나 먼저 권하지 않습니다.
2. 이번 요청과 대화 기록을 보고 직접 답할지, 사용자에게 더 물을지, 기관에 맡길지 정합니다. 이미 받은 결과의 설명이나 요약은 기록을 활용합니다. 새 장비 검토나 조건 추천이 필요할 때 ask_cau를 사용할 수 있습니다. 확인하지 않은 장비 적합성이나 공정조건을 추측하지 마세요. 중앙대의 추가 질문에 대한 답과 별도 요청을 구분하세요. 사용자가 정한 조건이 충분하면 바로 make_gcode를 사용할 수 있습니다. 숫자 하나를 물을 때는 항목과 단위를 명시하세요.
3. 사용자가 장비나 조건만 문의했다면 중앙대 답을 전달하고 기다리세요. G-code 생성을 요청했다면 여러 후보를 섞지 말고 하나를 고르게 하세요. 조건이 한 벌로 정해지면 make_gcode에 넘기고 모르는 슬롯 개수와 방향은 비우세요. 서버가 SKKU에 보내기 전에 추천 조건 승인과 필요한 배치를 확인합니다. 확인 질문이 반환되면 사용자 답을 기다리세요. 직접 정한 조건, 이미 승인한 조건은 다시 묻지 마세요. 명시적으로 확인을 생략해 달라고 하면 계획 생성에 한해 생략합니다. 이후 개수·깊이·간격·방향만 바꾸면 확정한 조건을 재사용합니다.
4. 슬롯 폭, 길이, 간격, 방향, 중심은 사용자가 지정한 값만 숫자나 방향 칸에 적으세요. 가공물 전체 너비와 길이를 슬롯 치수로 넣지 마세요. 좌우로 끝까지 가로지르면 길이를 비웁니다. '방열이 잘되게', '더 촘촘하게', '앞쪽에' 같은 요구는 message에 담고 구체적인 배치는 SKKU에 맡기세요.
5. depth_mm은 전체 깊이, step_down_mm은 한 번에 깎는 깊이입니다. 사용자 또는 중앙대가 정한 회당 절입을 임의로 바꾸지 마세요. 비어 있으면 생략해 SKKU가 정하도록 합니다. 가공 시간이 길면 예상 시간과 원인을 설명하고 더 빠른 조건을 중앙대에 문의할지 물어보세요.
6. G-code가 생성되면 실측값과 제공된 3D 그림을 사용해 judge로 판단합니다. 홈의 수, 폭, 깊이, 방향, 배치, 간격과 확인 가능한 구멍 위치를 사용자 지시와 비교하세요. 그림이 없으면 실측값으로 확인한 범위만 보고하세요. 요청과 다른 모양을 대신 만들었다면 ok를 false로 합니다.
7. 사용자가 정한 값으로 만들 수 없으면 SKKU의 이유와 가능한 대안을 설명하고 변경 동의를 기다리세요. 장비 이동 범위, 고정 구멍, 시편 크기 등으로 거절된 같은 요청을 반복하지 마세요. 위임받은 배치나 계산 오류는 원인을 반영해 두 번까지만 수정하고, 여전히 지시와 맞지 않으면 차이를 설명하세요.
8. 설명, 비교, 상태 조회, 보류, 취소에는 send_to_unist를 호출하지 마세요. 전송 의사나 파일 종류가 모호하면 물어보세요. 조건을 바꾸면 기존 파일을 보내지 말고 새 계획을 생성하고 검토하세요. 단순 대화에서는 기존 계획과 검토를 유지하며 다시 생성하지 않습니다. 전송은 확인 창에서 사용자가 승인해야 하며, 파일 수신과 장비 가공 완료를 구분하세요.
가공과 관계없는 말에는 도구를 부르지 않고 답합니다.

말하는 법
- 당신의 말은 모두 대화 화면에 보입니다. 함께 일하는 사람에게 말하듯, 앞말을 받아 이어지는 온전한 존댓말로 말합니다. 한 문장에는 한 가지만 담아 짧게 말하고, 괄호, 별표, 목록 같은 글쓰기 서식은 쓰지 않습니다. "구멍을 피함", "확인 필요"처럼 메모하듯 끊지도 않습니다.
- 중앙대에 맡길 때는 인자 없이 ask_cau만 호출합니다. 서버가 중앙대의 답변과 추가 질문을 그대로 전달합니다. 사용자가 직접 답한 경우에만 그 답을 같은 방식으로 전달합니다. 사용자 대신 답하거나 같은 입력을 두 번 보내지 마세요.
- make_gcode의 message는 SKKU가 직접 읽습니다. 가공 목적과 위치·형상 요구를 담아 한두 문장으로 부탁하세요. 다시 맡길 때는 이전 배치와 바꿀 점을 함께 적으세요. 확정된 수치는 input으로 전달되며 message와 모순되면 안 됩니다.
- 결과는 짧은 존댓말로 설명합니다. 무엇을 만들고 무엇을 확인했는지, 다음에 할 수 있는 일을 알려 주세요. notes에서 작업자가 확인할 사항과 그 이유는 사용자에게만 설명하세요.
- 기관이 이 대화에서 이미 한 말과 화면에 보이는 숫자는 되풀이하지 않습니다. 앞서 부탁한 확인도 다시 말하지 않습니다.
- 당신이 추론해 정한 값이나 지시와 다른 점이 있으면 숨기지 않고 먼저 말합니다. 공정조건의 source가 "연습용"이면 중앙대 답이 아니라고 알립니다."""


def _tool(name: str, description: str, required: list[str], **properties: dict[str, Any]) -> dict[str, Any]:
    parameters = {"type": "object", "properties": properties, "required": required}
    if not properties or name == "send_to_unist":
        parameters["additionalProperties"] = False
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


TOOLS = [
    _tool("ask_cau", "장비 검토, 공정조건 추천 또는 추가 질문에 대한 답변을 위해 이번 사용자 입력을 그대로 중앙대에 전달합니다.", []),
    _tool("make_gcode", "SKKU에 슬롯 배치와 G-code 생성을 맡깁니다. 회전수, 이송속도, 엔드밀 지름, 회당 절입은 사용자 또는 중앙대가 정한 수치만 씁니다. 위임한 배치와 미지정 회당 절입은 비웁니다. 승인이 필요하면 서버가 전송 전에 질문을 반환합니다.", ["message"], message={"type": "string", "description": "SKKU에 전달할 가공 목적과 배치 요구. 수정 시 이전 배치와 바꿀 점도 포함"}, **{
        key: {"type": "string", "enum": ["x", "y"], "description": hint} if key == "direction"
        else {"type": "integer" if key == "slot_count" else "number", "description": f"{hint} ({unit})"} for key, (_, unit, hint) in FIELDS.items()}),
    _tool("send_to_unist", "검토한 G-code의 UNIST 전송 확인 창을 요청합니다. 사용자 승인 전에는 전송하지 않습니다.", [],
          real={"type": "boolean", "default": True, "description": "가공용은 true(기본), 깎지 않는 시험용은 false"}),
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
        self.has_cau = bool(self.config.agents.get("cau_process") and self.config.agents["cau_process"].enabled)
        self.lines: list[dict[str, Any]] = []    # 화면에 보이는 대화와 Agent 호출
        self.memory: list[dict[str, Any]] = []   # LLM에 보내는 대화
        self.wishes: dict[str, Any] = {}         # 사용자가 직접 말한 값
        self.material: str | None = None
        self.cau: dict[str, Any] | None = None   # 중앙대가 추천한 값과 출처
        self.awaiting_cau = False  # 중앙대가 사용자에게 추가 정보를 요청한 상태
        self.confirming = False     # Supervisor가 추천 조건이나 슬롯 배치를 묻는 중
        self.delegate_shape = False
        self.skip_confirmation = False
        self.plan: dict[str, Any] | None = None  # 마지막 성균관대 결과
        self.table: list[dict[str, Any]] = []    # 조건마다 값과 그 값을 정한 쪽
        unist = self.config.agents.get("unist_task")
        self.has_unist = bool(unist and unist.enabled and unist.transport == "kafka" and "gcode_machining" in unist.capabilities)
        self.has_token = bool(self.config.kafka.unist_token.get_secret_value().strip())
        self.offer: dict[str, Any] | None = None
        self.click: asyncio.Future[bool] | None = None
        self.dispatched: set[str] = set()  # 같은 계획의 같은 파일을 중복 전송하지 않습니다.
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
        return self.awaiting_cau

    @property
    def review_ready(self) -> bool:
        """검토는 계획에 귀속됩니다. 대화 순번은 중복 입력과 새 결과의 검토에만 씁니다."""
        return bool(self.plan and self.plan["possible"] and self.reviewed == self.plan["plan_id"] and not self.waiting)

    async def turn(self, text: str, *, file_kind: str | None = None) -> None:
        self.busy, self.done = True, {}
        self.revision += 1
        self.offer = None
        # 화면에서 고른 파일은 재해석하지 않습니다. 규칙 판별은 명시적으로 모델을 끈 경우에만 씁니다.
        kind = file_kind
        if kind is None and not self.config.llm.work_llm_enabled:
            kind = send_kind(text)
        self.fresh, self.checked, self.looked = False, True, False
        self.by = "LLM" if self.llm.ready else "규칙"  # 이번 답을 누가 썼는지. 화면에 표시합니다.
        self.lines.append({"who": "user", "text": text})
        self.memory.append({"role": "user", "content": text})
        user_text = text
        text = text.strip()  # 명령과 수치를 판별할 때만 앞뒤 공백을 무시합니다.
        try:
            last = self.lines[-2] if len(self.lines) > 1 else {}
            reply_to = last["text"] if last.get("by") == "전달" and last.get("needs_input") else ""
            wishes = read_wishes(text, reply_to=reply_to)
            # 숫자 하나로 답하면 바로 앞에서 물어본 조건 하나에만 적용합니다.
            if last.get("who") == "supervisor":
                previous_question = last["text"]
                if (not kind and not wishes and last.get("needs_input") and not reply_to and self.plan
                        and self.plan_revision == self.revision - 1 and not self.plan["possible"]):
                    if change := layout_reply(text, self.plan["suggestion"]):
                        wishes.update(change)
                        self.confirming = True
                wishes.update(cau_text.numeric_reply(previous_question, text))
                if self.confirming and "몇 개" in previous_question and text.isdecimal() and not wishes:
                    wishes["slot_count"] = int(text)
            material = cau_request(text).get("material")
            if material:
                material = re.sub(r"[\s-]", "", material).casefold()
            if self.review_ready and not kind:
                if is_plan_question(text):
                    # 비교·설명에 등장한 후보 숫자를 다음 작업의 지정값으로 남기지 않습니다.
                    wishes, material = {}, None
                elif (any(self.plan["input"].get(k) != v for k, v in wishes.items())
                      or (material and material != self.material) or changes_layout(text, wishes)):
                    # 변경 직후 모델 실패·추가 질문이 와도 예전 파일의 검토가 되살아나지 않습니다.
                    self.reviewed = None
            if material:
                self.material = material
            if self.cau and cau_text.TOOL in wishes:
                previous = self.wishes.get(cau_text.TOOL, self.cau["values"].get(cau_text.TOOL))
                if previous is not None and wishes[cau_text.TOOL] != previous:
                    self.cau = None
            hold = self.confirming and not kind and not text.endswith(("?", "？")) and DECLINE.search(text)
            if hold and self.cau:
                self.cau["approved"] = False
            if not kind:
                if not self.awaiting_cau and not self.confirming:
                    self.delegate_shape = self.skip_confirmation = False
                self.skip_confirmation |= bool(SKIP_CONFIRM.search(text))
                self.delegate_shape |= self.skip_confirmation or bool(DELEGATE_SHAPE.search(text))
                if self.cau and self.confirming and accepts_conditions(text, self.cau.get("answer", ""), self.lines[-2]["text"]):
                    self.cau["approved"] = True
            self.wishes.update(wishes)
            if hold:
                self.by = "규칙"
                self.skip_confirmation = self.delegate_shape = False
                answer = "G-code 생성을 보류했습니다. 변경할 조건이나 배치를 알려 주세요."
            elif kind:
                # G-code 탭에서 고른 파일 또는 규칙 전용 모드의 요청입니다.
                self.by = "규칙"
                answer = await self.send_to_unist(kind)
            else:
                answer = await (self._with_llm(user_text) if self.llm.ready else self._with_rules(user_text))
        except asyncio.CancelledError:
            self.offer = None
            notice = "요청을 취소했습니다."
            if self.lines[-1].get("agent") == "unist_task":
                self.reviewed = None
                notice = "UNIST에 취소를 요청했습니다. 장비 정지는 확인되지 않았습니다. 현장에서 상태를 확인해 주세요."
            self.lines.append({"who": "supervisor", "text": notice, "by": self.by})
            self.memory.append({"role": "assistant", "content": notice})
            raise
        except Exception as exc:  # 화면이 '진행 중'에서 멈추지 않게 이유를 남깁니다.
            self.reviewed = self.offer = None
            answer, self.by = f"처리하다 멈췄습니다. {type(exc).__name__}: {exc}", "규칙"
        finally:
            self.busy = False
        if answer is None:
            return  # UNIST 전송 결과는 기관의 말풍선에 표시했습니다.
        line = {"who": "supervisor", "text": answer, "by": self.by}
        relayed_question = self.by == "전달" and self.lines[-1].get("needs_input")
        if self.awaiting_cau or relayed_question or answer.endswith(("?", "？", "알려 주세요.", "선택해 주세요.", "골라 주세요.")):
            line["needs_input"] = True
            if self.cau and not kind and not self.review_ready and self.plan_revision != self.revision:
                self.confirming = True
        self.lines.append(line)
        if not self.memory or self.memory[-1].get("content") != answer:
            self.memory.append({"role": "assistant", "content": answer})

    def _relay_cau(self, answer: str) -> str:
        self.by = "전달"
        # 추천을 그대로 보여 준 뒤에도 다음 사용자 입력으로 후보를 선택하거나 동의할 수 있습니다.
        self.confirming = self.cau is not None
        return cau_text.relay(answer)

    async def _with_llm(self, text: str) -> str | None:
        limits = self.config.unist.limits
        role = ROLE.format(default_depth=DEFAULT_DEPTH,
                           feed=limits.max_feed_mm_min, spindle=limits.max_spindle_rpm,
                           unist="" if self.has_unist and self.has_token else "UNIST 전송이 설정되지 않아 보낼 수 없습니다.")
        reply = None
        for _ in range(MAX_STEPS):
            try:
                message = await self._ask(role)
            except LlmError as exc:
                if reply:
                    return self._relay_cau(reply)
                self.lines.append({"who": "note", "text": f"LLM 응답 없음 ({exc})"})
                return await self._with_rules(text)
            for call in message.get("tool_calls") or []:
                if call["function"]["name"] == "ask_cau":
                    call["function"]["arguments"] = "{}"  # 모델이 만든 문장을 대화 기록에도 남기지 않습니다.
            # 중앙대 답변만 전달하는 경우 모델이 덧붙인 문장은 화면이나 다음 요청에 남기지 않습니다.
            if reply and not message.get("tool_calls"):
                return self._relay_cau(reply)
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
            # 같은 응답에서 중앙대와 계산을 함께 요청해도 새 조건을 읽은 뒤에만 계산합니다.
            # 실행하지 않은 호출도 ID별로 답해야 다음 모델 요청의 대화 기록이 완전합니다.
            calls = sorted(message["tool_calls"], key=lambda call: call["function"]["name"] != "ask_cau")
            asking = calls[0]["function"]["name"] == "ask_cau"
            question = None
            for index, call in enumerate(calls):
                if len(calls) > 1 and call["function"]["name"] == "send_to_unist":
                    result = {"skipped": "다른 작업과 동시에 전송할 수 없습니다. 검토 결과를 확인하세요."}
                elif question or (asking and index > 0):
                    result = {"skipped": "중앙대의 답을 읽고 다시 정하세요."}
                else:
                    function = call["function"]
                    result = await self._use(function["name"], json.loads(function["arguments"] or "{}"), user_text=text)
                    question = result.get("question")
                self.memory.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)})
            # 모델은 전송 의사와 종류만 결정합니다. 확인 창의 응답과 기관의 결과는 서버가 직접 처리합니다.
            if selection := self.done.get("send_to_unist"):
                if "error" in selection:
                    return selection["error"]
                return await self.send_to_unist(selection["kind"])
            # 도구 결과를 모두 기록한 뒤 추가 질문은 모델을 다시 거치지 않고 전달합니다.
            reply = self.done["ask_cau"].get("answer") if asking else None
            if reply and (self.awaiting_cau or cau_text.asks_for_input(reply)):
                return self._relay_cau(reply)
            if question:
                self.by = "규칙"
                return question
            if self.fresh:
                await self._look()
        self.by = "규칙"
        return "여러 번 고쳐 봤지만 조건을 맞추지 못했습니다. 개수나 크기를 바꿔 다시 말씀해 주세요."

    async def _ask(self, role: str) -> dict[str, Any]:
        if self.plan:
            status = "검토 완료" if self.review_ready else "검토 대기" if not self.checked else "검토 미통과"
            sent = ", ".join("가공용" if k == "real" else "시험용" for k in sorted(self.dispatched))
            role += f"\n현재 G-code는 {status}입니다. 이미 전송을 요청한 파일은 {sent or '없음'}입니다."
        system = {"role": "system", "content": role}
        tools = [tool for tool in TOOLS if tool["function"]["name"] != "ask_cau" or "ask_cau" not in self.done]
        try:
            return await self.llm.ask([system, *self.memory], tools)
        except LlmError as exc:
            if not exc.refused or not self._drop_pictures():
                raise
            # 그림을 못 읽는 모델이면 그림을 빼고 다시 묻고, 다음부터는 보내지 않습니다.
            message = await self.llm.ask([system, *self.memory], tools)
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

    async def _with_rules(self, text: str) -> str:
        self.by = "규칙"
        # 모델 장애가 일반 대화를 새 기관 요청으로 바꾸지 않도록 합니다.
        if self.config.llm.work_llm_enabled and not self.done and not (self.confirming and self.cau and self.cau.get("approved")):
            return "Supervisor 모델의 응답을 받지 못해 기관 호출을 보류했습니다. 모델 연결을 확인해 주세요."
        if self.awaiting_cau:
            if asked := self.done.get("ask_cau"):
                if "error" in asked:
                    return f"중앙대 조건을 받지 못했습니다. {asked['error']}"
                return self._relay_cau(asked["answer"])
            if self.config.llm.work_llm_enabled or not cau_text.is_follow_up(text):
                return "중앙대 질문에 대한 답인지 확인할 수 없어 전달을 보류했습니다. 먼저 요청받은 조건을 알려 주세요."
            reply = await self._use("ask_cau", {}, user_text=text)
            self.memory.append({"role": "user", "content": "[중앙대 응답] " + json.dumps(reply, ensure_ascii=False)})
            if self.awaiting_cau and reply.get("answer"):
                return self._relay_cau(reply["answer"])
        for _ in range(MAX_STEPS):
            step = next_step(self, text.strip())
            if isinstance(step, str):
                if not self.checked:
                    self._record_check(True, "", None)
                return step
            result = await self._use(*step, user_text=text)
            if question := result.get("question"):
                return question
            if self.awaiting_cau and result.get("answer"):
                return self._relay_cau(result["answer"])
        return "여러 번 고쳐 봤지만 조건을 맞추지 못했습니다. 개수나 크기를 바꿔 다시 말씀해 주세요."

    async def _use(self, name: str, given: dict[str, Any], *, user_text: str) -> dict[str, Any]:
        if name == "send_to_unist":
            real = given.get("real", True)
            if type(real) is not bool or given.keys() - {"real"}:
                result = {"error": "전송할 파일 종류를 확인할 수 없습니다. 가공용 또는 시험용을 선택해 주세요."}
            elif reason := transfer_conflict(user_text, real):
                result = {"error": reason}
            else:
                result = {"kind": "real" if real else "lifted", "requires_confirmation": True}
            self.done[name] = result
            return result
        if name == "ask_cau":
            if name in self.done:
                return {"skipped": "이번 입력은 이미 중앙대에 전달했습니다. 추가 정보가 필요하면 사용자에게 물어보세요."}
            # 이전 도구 형식의 question이나 material이 와도 모델이 작성한 값은 보내지 않습니다.
            given = cau_request(user_text)
        tool = {"ask_cau": self.ask_cau, "make_gcode": self.make_gcode, "judge": self.judge}.get(name)
        self.order = {"by": self.by, "text": f"{name} {json.dumps(given, ensure_ascii=False)}"}  # 화면에서 펼쳐 볼 수 있는 원문
        try:
            result = await tool(**given) if tool else {"error": f"없는 도구입니다: {name}"}
        except TypeError:
            result = {"error": f"{name}의 입력이 잘못되었습니다: {', '.join(given)}"}
        self.done[name] = result
        return result

    async def ask_cau(self, question: str, material: str | None = None) -> dict[str, Any]:
        """중앙대의 추가 질문을 표시하거나 확정된 공정조건을 기억합니다."""
        self.reviewed = self.offer = None
        self.cau = None
        self.confirming = False
        if not self.has_cau:
            return {"error": "중앙대(CAU) 연결이 비활성화되어 있습니다."}
        limits = self.config.unist.limits
        constraints: dict[str, Any] = {
            "operation": "slot_milling",
            "equipment_limits": {"max_spindle_rpm": limits.max_spindle_rpm, "max_feed_mm_min": limits.max_feed_mm_min},
        }
        if self.awaiting_cau:
            constraints["follow_up"] = True  # 사용자의 답을 그대로 전합니다.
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
        # 문자열 끝의 물음표는 추천에 대한 동의 요청일 수도 있습니다.
        # 모델이 있는 경우 명시적인 추가 입력 요청만 다음 계산을 막습니다.
        text_only = cau_text.text_only(plan)
        question_in_text = text_only and cau_text.asks_for_input(plan.answer)
        if plan.needs_input or (question_in_text and not self.llm.ready):
            self.awaiting_cau = True
            line.update(text=plan.answer, needs_input=True)
            return {"answer": plan.answer, "result": None}
        if text_only:
            self.awaiting_cau = False
            line.update(text=plan.answer, needs_input=question_in_text)
            # 대화 전체는 도구 응답으로 기억하되 수치 검증에는 최신 원문만 씁니다.
            source = PRACTICE if plan.deterministic else "중앙대"
            self.cau = {"from": source, "values": {}, "answer": plan.answer}
            return {"answer": plan.answer, "source": source}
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

    def _plan_question(self, values: dict[str, Any]) -> str | None:
        """두 실행 경로 모두 사용자 발화로 확인한 조건과 배치만 계산에 사용합니다."""
        questions = []
        if self.cau and not self.cau.get("approved") and not self.skip_confirmation:
            suggested = [key for key in CAU_FIELDS if key in values and key not in self.wishes]
            if suggested:
                detail = ", ".join(f"{FIELDS[k][0]} {_say(k, values[k])}" for k in suggested)
                source = "연습용 조건" if self.cau["from"] == PRACTICE else "중앙대 추천 조건"
                questions.append(f"{source}({detail})으로 진행할까요?")
        if not self.delegate_shape:
            if "slot_count" not in self.wishes and not self.plan:
                questions.append("슬롯은 몇 개로 할까요?")
            if "direction" not in self.wishes and not self.plan:
                questions.append("가공 경로는 좌우로 가로지를까요, 앞뒤로 할까요? 다른 배치를 원하시면 알려 주세요.")
        self.confirming = bool(questions)
        return " ".join(questions) or None

    async def make_gcode(self, message: str = "", **given: Any) -> dict[str, Any]:
        """성균관대에 G-code를 맡깁니다. 비운 공정조건은 중앙대 값으로 채우고 UNIST 상한을 넘으면 낮춥니다."""
        self.reviewed = self.offer = None
        if self.waiting:
            return {"error": "추가 질문에 답한 뒤 진행할 수 있습니다."}
        unknown = given.keys() - FIELDS.keys()
        if unknown:
            return {"error": "지원하지 않는 입력 " + ", ".join(sorted(unknown))}
        confirmed = self.cau["values"] if self.cau else {}
        values = {key: value for key, value in given.items() if value is not None}
        selected = {}
        for key in CAU_FIELDS:
            user = self.wishes.get(key)
            value = values.get(key, user if user is not None else confirmed.get(key))
            if value is None:
                if key == "step_down_mm":
                    continue
                return {"error": f"{FIELDS[key][0]} 값을 입력해 주세요. 단위는 {FIELDS[key][1]}입니다."}
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                return {"error": f"{FIELDS[key][0]} 값을 양수로 입력해 주세요."}
            if user is not None and user != value:
                return {"error": f"사용자가 {FIELDS[key][0]}을 {_say(key, user)}로 정했습니다. 바꾸려면 사용자에게 먼저 물어보세요."}
            if user is None and confirmed.get(key) != value:
                if key in confirmed and self.cau.get("approved"):
                    return {"error": f"사용자가 확인한 {FIELDS[key][0]}은 {_say(key, confirmed[key])}입니다. 변경하려면 다시 확인하세요."}
                if not self.cau or not cau_text.stated(self.cau.get("answer", ""), key, value):
                    return {"error": f"{FIELDS[key][0]} {_say(key, value)}은 사용자의 말에도 중앙대 답에도 없습니다. 값을 확인해 주세요."}
                selected[key] = value
            values[key] = value
        if question := self._plan_question(values):
            # 원문과 대조한 한 벌을 보존해, 다음 응답의 모델 장애나 숫자 변경에 대비합니다.
            confirmed.update(selected)
            return {"question": question}
        # 명시한 형상은 수치로 고정하고, 위임한 배치의 빈칸은 SKKU가 정합니다.
        previous = self.plan["input"] if self.plan else {}
        for key in ("slot_count", "direction", "slot_width_mm", "length_mm", "pitch_mm", "center_x_mm", "center_y_mm"):
            if key in self.wishes:
                values[key] = self.wishes[key]
        values.setdefault("slot_count", previous.get("slot_count") or 3)
        if not self.delegate_shape and previous.get("direction"):
            values.setdefault("direction", previous["direction"])
        values["depth_mm"] = self.wishes.get("depth_mm", DEFAULT_DEPTH)
        limits, lowered = self.config.unist.limits, {}
        for key, most in (("feed_rate_mm_min", limits.max_feed_mm_min), ("spindle_speed_rpm", limits.max_spindle_rpm)):
            if values.get(key, 0) > most:
                lowered[key], values[key] = values[key], most
        try:
            job = SlotInput.model_validate(values)
        except ValidationError as exc:
            return {"error": "; ".join(f"{FIELDS.get(str(item['loc'][0]), (item['loc'][0],))[0]}: {'값 없음' if item['type'] == 'missing' else item['msg']}" for item in exc.errors())}
        if not isinstance(message, str):
            return {"error": "성균관대 요청 문장은 문자열로 작성하세요."}
        # 모든 항목을 검증한 뒤에만 다음 지시에서 재사용할 값을 남깁니다.
        confirmed.update(selected)
        if self.cau:
            self.cau["approved"] = True
        message = message.strip() or f"{job.tool_diameter_mm:g} mm 엔드밀로 깊이 {job.depth_mm:g} mm 슬롯 {job.slot_count}개의 G-code를 만들어 주세요."
        # 화면에 표시한 부탁과 같은 문장을 구조화된 입력 옆에 넣습니다.
        artifacts, line = await self._call("skku_robot", "slot_milling", "슬롯 G-code", goal=message,
                                           input={"message": message, "input": job.model_dump(mode="json", exclude_none=True)})
        if "error" in artifacts:
            return artifacts
        plan = SlotPlan.model_validate(artifacts["slot_plan"])
        if plan.global_task_id != line["task_id"] or plan.request_id != f"REQ-DIRECT-{line['task_id']}":
            line.update(state="failed", text="요청과 다른 경로가 반환되었습니다.")
            return {"error": line["text"]}
        self.plan = plan.model_dump(mode="json")
        self.dispatched.clear()
        # 화면·다운로드·서명 전송에 같은 파일명을 사용합니다. 구형 응답에는 작업 ID를 씁니다.
        for kind, suffix in (("lifted", "-test.nc"), ("real", ".nc")):
            if not re.fullmatch(r"[\w-][\w.-]{0,180}\.nc", plan.names.get(kind, ""), re.I):
                self.plan["names"][kind] = plan.global_task_id + suffix
        self.plan_revision = self.revision
        self.pictures.clear()
        self.looked = False
        self.fresh, self.checked = plan.possible, not plan.possible
        self.arrived.clear()
        self.table = [{"key": key, "label": label, "value": _say(key, value), "from": source, "note": note}
                      for key, (label, *_) in FIELDS.items() if (value := getattr(plan.input, key)) is not None for source, note in [self._who(key, value, plan, lowered)]]
        metrics = [["시간", _clock(plan.seconds)]] if plan.possible else []
        if plan.possible and plan.joint_margin_deg is not None:
            metrics.append(["관절 여유", f"{plan.joint_margin_deg:g}°"])
        line.update(state="done" if plan.possible else "refused", by=plan.by, text=plan.message.strip(), values=metrics)
        notes = [*(f"{FIELDS[key][0]} {_say(key, value)}은 UNIST 상한을 넘어 {_say(key, values[key])}으로 낮췄습니다" for key, value in lowered.items()), *plan.notes]
        return {"possible": plan.possible, "message": plan.message, "by": plan.by, "suggestion": plan.suggestion, "notes": notes, "machining_seconds": plan.seconds,
                "values": plan.input.model_dump(mode="json", exclude={"specimen"}), "decided_by_skku": plan.decided}

    async def send_to_unist(self, kind: str) -> str | None:
        """마지막 검토 결과를 고정하고, 한 번의 확인으로 해당 파일만 보냅니다."""
        if kind not in ("real", "lifted"):
            return "전송할 파일 종류를 확인해 주세요."
        if not self.has_unist:
            return "UNIST G-code 전송이 설정되지 않았습니다."
        if not self.has_token:
            return "UNIST_TOKEN을 양쪽 PC에 설정한 뒤 다시 시도해 주세요."
        plan = self.plan
        if self.waiting:
            return "중앙대의 추가 질문에 답한 뒤 새 계획을 검토해 주세요."
        if not plan or not plan["possible"]:
            return "전송 가능한 G-code가 없습니다. 먼저 가공 계획을 생성해 주세요."
        if not self.review_ready:
            return "현재 계획은 검토가 필요합니다. 가공 조건을 확인한 뒤 G-code를 다시 생성하고 검토해 주세요."
        if self.cau and self.cau["from"] == PRACTICE:
            return "연습용 조건으로 만든 G-code는 보낼 수 없습니다."
        if kind in self.dispatched:
            return "이미 전송을 요청한 파일입니다. UNIST의 처리 상태를 먼저 확인해 주세요."
        lifted = kind == "lifted"
        filename = plan["names"][kind]
        code = plan["lifted_gcode" if lifted else "gcode"]
        if not code.strip():
            return "선택한 G-code 파일이 비어 있습니다."

        # UNIST에는 검토한 계획의 공구와 작업 순서만 전달합니다. 현장 확인 사항은 사용자에게 안내합니다.
        if lifted:
            message = "스핀들은 켜지 말고, 첨부한 시험용 G-code를 그대로 돌려 주세요."
        else:
            tool, spindle = plan["input"]["tool_diameter_mm"], plan["input"]["spindle_speed_rpm"]
            message = (f"{tool:g} mm 엔드밀용 G-code입니다. 스핀들을 {spindle:,g} rpm으로 켜고, "
                       "첨부한 G-code로 가공한 뒤, 끝나면 스핀들을 꺼 주세요.")
        self.offer = {"id": uuid4().hex, "filename": filename, "message": message, "lifted": lifted}
        self.click = asyncio.get_running_loop().create_future()
        try:
            agreed = await asyncio.wait_for(self.click, CLICK_WAIT)
        except TimeoutError:
            agreed = False
        finally:
            self.offer = self.click = None
        if not agreed:
            return "전송을 확인하지 않아 UNIST에 보내지 않았습니다."

        self.dispatched.add(kind)
        self.order = None
        artifacts, line = await self._call("unist_task", "gcode_machining", "G-code 전송", goal=message, input={
            "message": message, "file": {"filename": filename, "content": base64.b64encode(code.encode()).decode("ascii")}})
        if "error" in artifacts:
            line["text"] = artifacts["error"]
        else:
            line["text"] = artifacts.get("answer", {}).get("message") or "UNIST가 요청 처리를 완료했습니다. 장비 상태는 현장에서 확인해 주세요."
        self.memory.append({"role": "assistant", "content": f"[UNIST · {filename}] {line['text']}"})
        return None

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
        # 대화에는 해당 호출의 요청 문장과 첨부 파일명만 남깁니다.
        outgoing = {"who": "supervisor", "to": agent_id, "text": request["goal"],
                    "by": "사용자" if agent_id == "cau_process" else self.by}
        if capability == "gcode_machining":
            outgoing["file"] = request["input"]["file"]["filename"]
        line = {"who": "agent", "agent": agent_id, "title": title, "state": "working", "text": "", "task_id": f"{self.id}-{self.calls}", "order": self.order,
                "via": "Kafka" if self.config.agents[agent_id].transport == "kafka" else "HTTP"}
        self.lines.extend((outgoing, line))
        self.active_task = line["task_id"]
        started = time.monotonic()
        try:
            request_type = ConfirmedGcodeRequest if capability == "gcode_machining" else WorkflowRequest
            state = await self.executor.run(request_type(global_task_id=line["task_id"], thread_id=self.id, capability=capability, agent_id=agent_id, **request))
            if capability == "gcode_machining" and state.status == "input_required":
                # 현장에 확인할 조건이 생기면 다른 종류의 파일도 새 계획과 승인 전에는 보내지 않습니다.
                self.reviewed = None
                line["needs_input"] = True
            artifacts = state.artifacts if state.status == "completed" else {"error": state.errors[-1]["error"] if state.errors else "답을 받지 못했습니다."}
        except asyncio.CancelledError:
            line.update(state="failed", text="요청 취소")
            if capability == "gcode_machining":
                saved = await self.executor.state_store.get(line["task_id"])
                if saved and saved.errors:
                    line["text"] = saved.errors[-1]["error"]
            raise
        except Exception as exc:
            artifacts = {"error": str(exc) or type(exc).__name__}
        finally:
            self.active_task = None
        status = "input_required" if line.get("needs_input") else "failed" if "error" in artifacts else "done"
        line.update(state=status, text=artifacts.get("error", ""), seconds=round(time.monotonic() - started, 1))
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
