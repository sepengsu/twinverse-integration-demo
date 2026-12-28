"""Supervisor 요청을 기관별 A2A 입력으로 만들고 CAU 결과를 SKKU 입력으로 변환합니다."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_shared.config import UnistLimits, UnistSiteConfig
from cau.backend import CauBackendError
from cau.contracts import (
    EquipmentSelectionRequest,
    ProcessInformationRequest,
    ProcessPlanArtifact,
    ProcessPlanningRequest,
)
from cau.plan_b import LIMIT_COLUMNS, violations
from skku.models import RobotTaskInput, RobotTaskRequest
from skku.surface_path import SurfacePathArtifact, SurfacePathInput, SurfacePathRequest, SurfaceRegion
from super_agent.supervisor.workflow import PathExecutionInput, WorkflowRequest
from unist.contracts import TaskExecutionRequest


def build_direct_request(request: WorkflowRequest, *, default_source: str) -> dict:
    """선택한 기능의 입력 형식에 맞추되, 작업 연결 ID는 Supervisor가 지정합니다."""
    if not isinstance(request.input.get("constraints", {}), dict):
        raise ValueError("기능별 입력의 constraints는 JSON 객체여야 합니다.")
    correlation = {
        "schema_version": request.schema_version,
        "request_id": request.request_id or f"REQ-DIRECT-{request.global_task_id}",
        "global_task_id": request.global_task_id,
        "capability": request.capability,
    }
    if request.capability in {"robot_path_planning", "robot_state_query", "path_validation"}:
        robot_input = {
            "goal": request.goal, "part_id": request.part_id or None,
            "source": request.source or default_source,
            "destination": request.destination or request.requested_machine_id,
            **request.input,
        }
        constraints = {**request.constraints, **request.input.get("constraints", {})}
        if request.capability == "robot_path_planning" and "known_objects" not in constraints:
            constraints["known_objects"] = [robot_input[key] for key in ("source", "destination") if robot_input.get(key)]
        robot_input["constraints"] = constraints
        robot_input.setdefault("target_equipment_id", robot_input.get("destination"))
        return RobotTaskRequest(**correlation, input=RobotTaskInput.model_validate(robot_input), execution_mode="plan_only").model_dump(mode="json")

    models = {"process_planning": ProcessPlanningRequest, "equipment_selection": EquipmentSelectionRequest, "process_information": ProcessInformationRequest}
    model = models.get(request.capability)
    if model is not None:
        values = dict(request.input)
        if request.thread_id:
            values["thread_id"] = request.thread_id
        if request.capability != "process_information":
            if request.part_id:
                values.setdefault("part_id", request.part_id)
            values["constraints"] = {**request.constraints, **values.get("constraints", {})}
        if request.capability == "process_planning":
            values.setdefault("requested_machine_id", request.requested_machine_id or request.destination)
            values["constraints"].setdefault("goal", request.goal)
        if request.capability == "process_information":
            values.setdefault("topic", request.goal)
        return model.model_validate({**values, **correlation}).model_dump(mode="json", exclude_none=True)

    # 아직 전용 형식이 없는 기능은 원본 입력을 전달합니다.
    # 요청 ID와 기능 이름은 사용자 입력보다 Supervisor 값이 우선합니다.
    return {**request.input, **correlation}


class ProcessPlanToRobotTaskTransformer:
    """CAU 공정 결과의 설비 ID를 SKKU 경로의 목적지로 바꿉니다."""

    def __init__(self, *, default_source: str) -> None:
        if not default_source:
            raise ValueError("default_source must be configured for the pilot transformer.")
        self.default_source = default_source

    def transform(self, process_plan: ProcessPlanArtifact, workflow_request: WorkflowRequest) -> RobotTaskRequest:
        if not process_plan.part_id:
            raise TransformationInputError("ProcessPlanArtifact.part_id is required.")
        if not process_plan.machine_id:
            raise TransformationInputError("ProcessPlanArtifact.machine_id is required.")

        source = self._source_from_request_or_process_data(process_plan, workflow_request)
        if not source:
            raise TransformationInputError("Robot planning source is required.")

        # 목적지는 사용자가 다시 입력한 값이 아니라 CAU가 확정해 반환한 machine_id입니다.
        destination = process_plan.machine_id
        return RobotTaskRequest(
            request_id=f"REQ-RP-{workflow_request.global_task_id}",
            global_task_id=workflow_request.global_task_id,
            capability="robot_path_planning",
            input=RobotTaskInput(
                goal=f"Move {process_plan.part_id} from {source} to {destination}",
                part_id=process_plan.part_id,
                source=source,
                destination=destination,
                target_equipment_id=destination,
                constraints={
                    "known_objects": [source, destination],
                },
            ),
            execution_mode="plan_only",
        )

    def _source_from_request_or_process_data(
        self,
        process_plan: ProcessPlanArtifact,
        workflow_request: WorkflowRequest,
    ) -> str:
        # 출발지는 사용자 지정 → 공정 단계의 source/station → 기본값 순으로 찾습니다.
        if workflow_request.source:
            return workflow_request.source

        for operation in process_plan.operations:
            source = _string_from_mapping(operation.parameters, "source")
            if source:
                return source
            if operation.name.lower() == "load":
                station = _string_from_mapping(operation.parameters, "station")
                if station:
                    return station

        return self.default_source


class MachiningConditions(BaseModel):
    """중앙대가 추천한 조건과, UNIST 범위에 맞춰 이번 작업에 실제로 쓰는 조건."""

    model_config = ConfigDict(extra="forbid")

    artifact_type: Literal["machining_conditions"] = "machining_conditions"
    global_task_id: str
    plan_id: str
    source: str
    recommended: dict[str, float]
    spindle_speed_rpm: float
    feed_rate_mm_min: float
    adjustments: list[str] = Field(default_factory=list)


def process_request(request: WorkflowRequest, site: UnistSiteConfig) -> dict[str, Any]:
    """T1. 장비 한계를 함께 보내 중앙대가 범위 안의 조건을 고를 수 있게 합니다."""
    options = PathExecutionInput.model_validate(request.input)
    limits = site.limits
    device = request.constraints.get("equipment_limits", {})
    if not isinstance(device, dict):
        raise TransformationInputError("equipment_limits에는 장비 한계를 객체로 지정하세요.")
    device = dict(device)
    for key, maximum in (("max_feed_mm_min", limits.max_feed_mm_min), ("max_spindle_rpm", limits.max_spindle_rpm)):
        bound = device.get(key, maximum)
        if type(bound) not in (int, float) or not 0 <= bound < math.inf:
            raise TransformationInputError(f"{key} 값이 잘못되었습니다.")
        device[key] = min(maximum, bound)
    return ProcessPlanningRequest(
        request_id=f"REQ-PP-{request.global_task_id}", global_task_id=request.global_task_id, part_id=request.part_id,
        material=options.material, requested_machine_id=request.requested_machine_id or site.robot_id,
        thread_id=request.thread_id,
        constraints={
            **request.constraints, "goal": request.goal,
            "equipment_limits": device,
        },
    ).model_dump(mode="json", exclude_none=True)


def validate_cau_report(plan: ProcessPlanArtifact, request: WorkflowRequest, site: UnistSiteConfig) -> None:
    """CAU가 선택한 행과 실제 경로 입력을 대조합니다. 합성 조건은 모의 실행만 허용합니다."""
    report = plan.cau_report
    if report is None:
        return
    thread_id = request.thread_id or (request.input.get("thread_id") if request.workflow_mode == "direct" else None)
    if report.thread_id != (thread_id or request.global_task_id):
        raise TransformationInputError("중앙대 응답의 thread_id가 요청과 다릅니다.")
    if report.metadata.get("demo") is not True:
        return
    if request.workflow_mode == "process_path_execution":
        if PathExecutionInput.model_validate(request.input).execution_mode != "unity_simulation":
            raise TransformationInputError("중앙대 데모의 합성 조건은 트윈 시뮬레이션에만 사용할 수 있습니다.")
        if plan.machine_id != site.robot_id or plan.request_id != f"REQ-PP-{request.global_task_id}":
            raise TransformationInputError("중앙대 응답의 장비 또는 공정 요청 ID가 다릅니다.")
    rows = report.table.get("rows")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict) or len(plan.operations) != 1:
        raise TransformationInputError("중앙대 데모 후보표 또는 공정 단계가 잘못되었습니다.")
    selected = rows[0]
    params = plan.operations[0].parameters
    if not selected.get("candidate") or selected["candidate"] != report.metadata.get("selected") or any(
        selected.get(k) != params.get(k) for k in ("candidate", *LIMIT_COLUMNS.values())
    ):
        raise TransformationInputError("중앙대 선택 후보와 전달된 공정 조건이 다릅니다.")
    if request.workflow_mode == "process_path_execution":
        for key, bound in (("spindle_speed_rpm", site.limits.max_spindle_rpm), ("feed_rate_mm_min", site.limits.max_feed_mm_min)):
            value = _positive(selected.get(key))
            if value is None or value > bound:
                raise TransformationInputError("중앙대 데모 조건이 UNIST 장비 한계를 벗어났습니다.")
    if report.metadata.get("engine") == "rules":
        limits = report.metadata.get("applied_limits")
        if not isinstance(limits, dict):
            raise TransformationInputError("중앙대 데모의 적용 조건이 없습니다.")
        try:
            failures = violations(selected, limits)
        except CauBackendError as exc:
            raise TransformationInputError(str(exc)) from exc
        if failures:
            raise TransformationInputError("중앙대 데모의 선택 후보가 제약을 위반했습니다. " + ", ".join(failures))


def machining_conditions(plan: ProcessPlanArtifact, limits: UnistLimits) -> MachiningConditions:
    """공정계획에서 스핀들과 이송속도를 찾고 UNIST 상한을 넘는 값만 낮춥니다. 낮춘 내역은 남깁니다."""
    for operation in plan.operations:
        spindle, feed = (_positive(operation.parameters.get(key)) for key in ("spindle_speed_rpm", "feed_rate_mm_min"))
        if spindle is None or feed is None:
            continue
        adjustments = []
        if feed > limits.max_feed_mm_min:
            adjustments.append(f"이송속도 {feed:g} → {limits.max_feed_mm_min:g} mm/min (UNIST 상한)")
        if spindle > limits.max_spindle_rpm:
            adjustments.append(f"스핀들 {spindle:g} → {limits.max_spindle_rpm:g} rpm (UNIST 상한)")
        source = operation.parameters.get("source")
        return MachiningConditions(
            global_task_id=plan.global_task_id, plan_id=plan.plan_id,
            source=source if isinstance(source, str) and source else "연습용 숫자 (중앙대 답 아님)" if plan.deterministic else "중앙대 Agent",
            recommended={"spindle_speed_rpm": spindle, "feed_rate_mm_min": feed},
            spindle_speed_rpm=min(spindle, limits.max_spindle_rpm), feed_rate_mm_min=min(feed, limits.max_feed_mm_min),
            adjustments=adjustments,
        )
    raise TransformationInputError("중앙대 공정계획에 스핀들 회전수(spindle_speed_rpm)와 이송속도(feed_rate_mm_min)가 없습니다.")


def surface_path_request(request: WorkflowRequest, conditions: MachiningConditions, limits: UnistLimits) -> dict[str, Any]:
    """T2. 영역을 정하지 않았으면 UNIST가 받는 범위 전체를 씁니다."""
    options = PathExecutionInput.model_validate(request.input)
    region = options.region or SurfaceRegion(
        x_min_mm=limits.x_min_mm, x_max_mm=limits.x_max_mm, y_min_mm=limits.y_min_mm, y_max_mm=limits.y_max_mm,
    )
    gcode = options.execution_mode == "gcode"
    # G-code 방식에서는 UNIST 프로그램이 범위를 확인하지 않으므로 여기서 확인합니다.
    if gcode and not (limits.x_min_mm <= region.x_min_mm and region.x_max_mm <= limits.x_max_mm
                      and limits.y_min_mm <= region.y_min_mm and region.y_max_mm <= limits.y_max_mm):
        raise TransformationInputError(f"가공 범위가 UNIST 작업 범위 X {limits.x_min_mm:g}~{limits.x_max_mm:g}, "
                                       f"Y {limits.y_min_mm:g}~{limits.y_max_mm:g} mm를 벗어났습니다.")
    return SurfacePathRequest(
        request_id=f"REQ-SP-{request.global_task_id}", global_task_id=request.global_task_id,
        input=SurfacePathInput(
            gcode=gcode, lift_mm=options.lift_mm,
            part_id=request.part_id, region=region, step_over_mm=options.step_over_mm, approach_height_mm=options.approach_height_mm,
            feed_rate_mm_min=conditions.feed_rate_mm_min, spindle_speed_rpm=conditions.spindle_speed_rpm,
        ),
    ).model_dump(mode="json")


def execution_request(
    request: WorkflowRequest, path: SurfacePathArtifact, conditions: MachiningConditions, site: UnistSiteConfig,
) -> dict[str, Any]:
    """T3. 성균관대 경로를 UNIST Agent가 받는 형식으로 옮깁니다."""
    options = PathExecutionInput.model_validate(request.input)
    return TaskExecutionRequest(
        request_id=f"REQ-EXEC-{request.global_task_id}", global_task_id=request.global_task_id,
        execution_mode=options.execution_mode, path_id=path.path_id, scene_id=site.scene_id, robot_id=site.robot_id,
        frame_id=path.frame_id, unit=path.unit, tool_direction=path.tool_direction,
        feed_rate_mm_min=path.feed_rate_mm_min, spindle_speed_rpm=path.spindle_speed_rpm,
        targets=[target.model_dump() for target in path.targets],  # type: ignore[misc]
        notes=[f"부품: {request.part_id}", f"공정조건: {conditions.source}", *conditions.adjustments],
    ).model_dump(mode="json")


class TransformationInputError(ValueError):
    """Raised when upstream artifacts do not contain data required for transformation."""


def _positive(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def _string_from_mapping(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if isinstance(value, str) and value:
        return value
    return None
