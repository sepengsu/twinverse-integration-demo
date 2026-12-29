"""입력 하나를 Supervisor의 한 작업으로 연결하는 대화 세션입니다."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from agent_shared.config import UnistSiteConfig
from agent_shared.process_contracts import ProcessPlanArtifact
from agent_shared.task_contracts import TaskExecutionRequest, TaskResultArtifact, check_request
from skku.contracts import SurfacePathArtifact
from super_agent.supervisor import cau_text
from super_agent.supervisor.llm import Llm
from super_agent.supervisor.requests import (
    MachiningConditions,
    TransformationInputError,
    execution_request,
    machining_conditions,
    process_request,
    surface_path_request,
)
from super_agent.supervisor.workflow import RequestText, SharedTaskState, WorkflowRequest, WorkflowStatus


STAGES = (
    ("cau_process", "process_planning", "공정 조건 제안"),
    ("cau_process", "process_planning", "조건 조정"),
    ("cau_process", "process_planning", "최종 조건 선정"),
    ("skku_robot", "surface_path_planning", "경로 계산"),
    ("skku_robot", "surface_path_planning", "최종 경로 계산"),
    ("unist_task", "task_execution", "트윈 시뮬레이션"),
)


class ClientMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    text: RequestText = Field(max_length=2000)
    # 같은 입력을 재전송하거나 다른 탭에서 보낸 경우 새 호출로 처리하지 않습니다.
    revision: int = Field(ge=0, strict=True)
    step_over_mm: float | None = Field(default=None, ge=0.1, strict=True)
    approach_height_mm: float | None = Field(default=None, gt=0, strict=True)


@dataclass
class ClientSession:
    site: UnistSiteConfig
    id: str = field(default_factory=lambda: uuid4().hex)
    completed: int = 0
    awaiting_cau: bool = False
    turns: list[dict[str, Any]] = field(default_factory=list)
    conditions: MachiningConditions | None = None
    previous: dict[str, float] = field(default_factory=dict)
    path: SurfacePathArtifact | None = None
    options: dict[str, float] = field(default_factory=lambda: {"step_over_mm": 5, "approach_height_mm": 10})

    @property
    def busy(self) -> bool:
        return bool(self.turns and self.turns[-1]["status"] == "working")

    @property
    def last_for_agent(self) -> bool:
        return self.completed + 1 == len(STAGES) or STAGES[self.completed][0] != STAGES[self.completed + 1][0]

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id, "revision": len(self.turns), "completed": self.completed,
            "stages": [{"agent": agent, "title": title} for agent, _, title in STAGES],
            "turns": self.turns, "busy": self.busy, "options": self.options,
        }

    def prepare(self, message: ClientMessage) -> WorkflowRequest:
        """브라우저에서 기관, 이전 결과, 실행 모드를 지정할 수 없도록 서버에서 구성합니다."""
        if self.busy or self.completed == len(STAGES) or message.revision != len(self.turns):
            raise RuntimeError("진행 상태가 바뀌었습니다. 현재 단계를 확인하세요.")
        agent, capability, _ = STAGES[self.completed]
        options = message.model_dump(exclude={"text", "revision"}, exclude_none=True)
        if options and agent != "skku_robot":
            raise ValueError("경로 설정은 성균관대 단계에서만 변경할 수 있습니다.")
        request = WorkflowRequest(
            global_task_id=f"CHAT-{self.id}-{len(self.turns) + 1}", thread_id=self.id,
            goal=message.text, agent_id=agent, capability=capability, part_id="specimen_01",
            input={"execution_mode": "unity_simulation", **self.options, **options},
            metadata={"client_step": self.completed + 1},
        )
        if agent == "cau_process":
            payload = process_request(request, self.site)
            if self.awaiting_cau:
                payload["constraints"]["follow_up"] = True
        elif agent == "skku_robot":
            if self.conditions is None:
                raise ValueError("먼저 공정 조건을 확정하세요.")
            if request.input["approach_height_mm"] > self.site.limits.z_max_mm:
                raise ValueError(f"접근 높이의 상한은 {self.site.limits.z_max_mm:g} mm입니다.")
            payload = surface_path_request(request, self.conditions, self.site.limits)
            payload["input"]["goal"] = message.text
        else:
            if self.path is None or self.conditions is None:
                raise ValueError("먼저 경로를 확정하세요.")
            payload = execution_request(request, self.path, self.conditions, self.site)
            payload["notes"].append(message.text)

        # direct를 사용해야 이전 기관을 다시 부르지 않습니다.
        request.request_id = payload["request_id"]
        request.input = payload
        return request

    def begin(self, request: WorkflowRequest) -> None:
        self.turns.append({
            "step": self.completed + 1, "agent": request.agent_id, "text": request.goal,
            "task_id": request.global_task_id, "status": "working",
        })

    def fail(self, error: str) -> None:
        self.turns[-1].update(status="failed", answer=error[:800])
        if self.awaiting_cau:
            self.turns[-1]["needs_input"] = True

    async def finish(self, request: WorkflowRequest, state: SharedTaskState, llm: Llm | None) -> None:
        if state.status != WorkflowStatus.COMPLETED:
            detail = state.errors[-1].get("error") if state.errors else None
            self.fail(detail or "작업이 완료되지 않았습니다. 내용을 확인한 뒤 다시 보내세요.")
            return
        try:
            result = await self._accept(request, state.artifacts, llm)
        except (ValueError, KeyError) as exc:
            self.fail(f"기관 응답을 확인해 주세요. {exc}")
            return
        self.turns[-1].update(status="completed", **result)
        self.awaiting_cau = result.get("needs_input", False)
        if not self.awaiting_cau:
            self.completed += 1

    async def _accept(self, request: WorkflowRequest, artifacts: dict[str, Any], llm: Llm | None) -> dict[str, Any]:
        if request.agent_id == "cau_process":
            plan = ProcessPlanArtifact.model_validate(artifacts["process_plan"])
            if plan.request_id != request.request_id:
                raise ValueError("공정 계획의 요청 ID가 다릅니다.")
            response: dict[str, Any] = {"answer": plan.answer or f"{plan.machine_id} 공정 계획을 받았습니다."}
            response["relay"] = cau_text.relay(response["answer"])
            if plan.needs_input:
                return {**response, "needs_input": True}
            values = None
            if cau_text.text_only(plan):
                if (not llm or not llm.ready) and cau_text.asks_for_input(plan.answer):
                    return {**response, "needs_input": True}
                history = [{key: turn[key] for key in ("text", "answer", "question", "metrics") if key in turn}
                           for turn in self.turns]
                values, question = await cau_text.surface(llm, plan, history, preview=not self.last_for_agent,
                                                          previous=self.previous)
                if question:
                    if question != plan.answer:
                        response["question"] = question
                    return {**response, "needs_input": True}
            # 앞의 두 답변에는 조건이 아직 없을 수 있습니다.
            try:
                conditions = machining_conditions(plan, self.site.limits, values)
            except TransformationInputError:
                if self.last_for_agent:
                    raise
            else:
                self.previous = conditions.recommended.copy()
                response["metrics"] = [
                    f"이송 {conditions.feed_rate_mm_min:g} mm/min",
                    f"회전 {conditions.spindle_speed_rpm:g} rpm",
                    *conditions.adjustments,
                ]
                if self.last_for_agent:
                    self.conditions = conditions
            return response

        if request.agent_id == "skku_robot":
            path = SurfacePathArtifact.model_validate(artifacts["surface_path"])
            if path.request_id != request.request_id or not path.path_id:
                raise ValueError("경로의 요청 ID 또는 경로 ID를 확인하세요.")
            assert self.conditions is not None
            # 다음 단계에서 사용할 수 없는 경로라면 현재 단계에서 다시 계산하도록 합니다.
            preview = WorkflowRequest(global_task_id=request.global_task_id, goal=request.goal, part_id=request.part_id)
            job = TaskExecutionRequest.model_validate(execution_request(preview, path, self.conditions, self.site))
            problems = check_request(job, self.site)
            if problems:
                raise ValueError(" ".join(problems))
            self.path = path
            self.options = {k: request.input["input"][k] for k in self.options}
            return {
                "answer": "시뮬레이션에 사용할 최종 경로입니다." if self.last_for_agent else "경로를 계산했습니다.",
                "metrics": [f"간격 {self.options['step_over_mm']:g} mm", f"길이 {path.path_length_mm:g} mm",
                            f"예상 {path.estimated_seconds:g}초", f"경로점 {len(path.targets)}개"],
                "points": [p.position[:2] for p in path.targets],
            }

        result = TaskResultArtifact.model_validate(artifacts["task_result"])
        if result.execution_mode != "unity_simulation" or result.machine_motion != "none":
            raise ValueError("시뮬레이션 응답과 일치하지 않습니다. 현장 상태를 확인하세요.")
        return {"answer": result.message or "UNIST 작업이 완료되었습니다.",
                "metrics": [f"실행기 {result.executor}", f"계획 길이 {result.path_length_mm:g} mm"]}
