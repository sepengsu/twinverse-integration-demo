"""UNIST T3(task_execution) 요청과 결과의 형식입니다.

11/3 구상안 T3 예시의 바깥 필드를 유지하고, UNIST 갠트리 로봇팔에 필요한 좌표·이송속도·스핀들을 더했습니다.
좌표는 작업 원점(work_origin) 기준 mm입니다. TCP 모드에서는 UNIST 작업자가 외부 콘솔에서 원점을 확인하며,
x는 로봇팔 앞쪽, y는 왼쪽, z는 위쪽이 +입니다.
"""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_shared.config import UnistLimits, UnistSiteConfig


Number = Annotated[float, Field(allow_inf_nan=False)]
ExecutionMode = Literal["unity_simulation", "machine_dry_run"]
TargetRole = Literal["approach", "pass_start", "pass_end", "retract", "return", "waypoint"]
VERTICAL_TOOL = [0.0, 0.0, -1.0]


class UnistContract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PathTarget(UnistContract):
    target_id: str = Field(min_length=1, max_length=100)
    role: TargetRole = "waypoint"
    position: list[Number] = Field(min_length=3, max_length=3)


class TaskExecutionRequest(UnistContract):
    schema_version: Literal["1.0"] = "1.0"
    request_id: str = Field(min_length=1, max_length=200)
    global_task_id: str = Field(min_length=1, max_length=200)
    capability: Literal["task_execution"] = "task_execution"
    # unity_simulation: 트윈에서만 실행, machine_dry_run: 실제 장비를 시편에 닿지 않게 실행
    execution_mode: ExecutionMode = "unity_simulation"
    path_id: str = Field(min_length=1, max_length=200)
    scene_id: str = ""
    robot_id: str = ""
    frame_id: Literal["work_origin"] = "work_origin"
    unit: Literal["mm"] = "mm"
    tool_direction: list[Number] = Field(default_factory=lambda: list(VERTICAL_TOOL), min_length=3, max_length=3)
    feed_rate_mm_min: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    spindle_speed_rpm: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0
    targets: list[PathTarget] = Field(min_length=2, max_length=5000)
    # 화면에 보여 줄 설명입니다(공정조건 출처, 조정 내역). 동작에는 쓰지 않습니다.
    notes: list[str] = Field(default_factory=list, max_length=20)

    def path_length_mm(self) -> float:
        points = [target.position for target in self.targets]
        return sum(math.dist(a, b) for a, b in zip(points, points[1:]))

    def estimated_seconds(self) -> float:
        return self.path_length_mm() / self.feed_rate_mm_min * 60.0


class TaskResultArtifact(UnistContract):
    """T3 결과. 승인, 트윈 실행, 실제 장비 지령은 서로 다른 값으로 남깁니다."""

    schema_version: Literal["1.0"] = "1.0"
    artifact_type: Literal["task_result"] = "task_result"
    request_id: str
    global_task_id: str
    path_id: str
    status: Literal["completed", "rejected_by_operator", "stopped", "failed"]
    message: str = ""
    execution_mode: ExecutionMode
    # unity: UNIST 트윈, fake_unity: Unity 없이 통신만 시험하는 대역
    executor: Literal["unity", "fake_unity", "none"] = "none"
    operator_approved: bool = False
    simulation_completed: bool = False
    # none: 장비 지령 없음, commanded: 장비가 연결된 상태로 지령을 보냄(도달 여부는 현장에서 확인)
    machine_motion: Literal["none", "commanded", "unknown"] = "none"
    timestamps: dict[str, str] = Field(default_factory=dict)
    feed_rate_mm_min: float
    spindle_speed_rpm: float
    spindle_commanded_rpm: float = 0.0
    # 요청한 경로의 길이와 시간. 시작 위치에서 첫 점까지 가는 이동은 executed_*와 travelled_mm에만 들어갑니다.
    path_length_mm: float
    planned_seconds: float
    executed_seconds: float | None = None
    travelled_mm: float | None = None
    progress: float = 0.0
    max_deviation_mm: float | None = None
    final_error_mm: float | None = None
    # TCP stop 응답 전용. 실행하지 않았거나 구버전인 경우 측정값은 없습니다.
    stop_confirmed: bool | None = Field(default=None, strict=True)
    pending_after_stop: int | None = Field(default=None, ge=0, strict=True)
    rpm_after_stop: Number | None = Field(default=None, strict=True)

    min_joint_margin_deg: float | None = None
    origin_tcp_mm: list[float] | None = None
    gantry_mm: list[float] | None = None
    # [초, x, y, z] (작업 원점 기준 mm)
    trace: list[list[float]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("pending_after_stop", mode="before")
    @classmethod
    def decode_pending(cls, value: Any) -> Any:
        # A2A의 protobuf Struct가 정수도 double로 전달합니다. 소수, 문자열, bool은 허용하지 않습니다.
        return int(value) if type(value) is float and value.is_integer() else value


class ErrorArtifact(UnistContract):
    schema_version: Literal["1.0"] = "1.0"
    artifact_type: Literal["error"] = "error"
    request_id: str | None = None
    global_task_id: str | None = None
    capability: str | None = None
    error_code: str
    message: str
    details: list[str] = Field(default_factory=list)


def check_request(request: TaskExecutionRequest, site: UnistSiteConfig) -> list[str]:
    """움직이기 전에 요청이 UNIST 범위 안인지 확인합니다. 문제가 없으면 빈 목록입니다."""
    limits, problems = site.limits, []
    if request.scene_id and request.scene_id != site.scene_id:
        problems.append(f"scene_id가 다릅니다: 요청 {request.scene_id}, 이 PC {site.scene_id}")
    if request.robot_id and request.robot_id != site.robot_id:
        problems.append(f"robot_id가 다릅니다: 요청 {request.robot_id}, 이 PC {site.robot_id}")
    if request.execution_mode == "machine_dry_run" and not site.allow_machine_run:
        problems.append("이 PC는 실제 장비 실행을 받지 않도록 설정돼 있습니다(UNIST_ALLOW_MACHINE_RUN=false).")
    if request.feed_rate_mm_min > limits.max_feed_mm_min:
        problems.append(f"이송속도 {request.feed_rate_mm_min:g} mm/min이 상한 {limits.max_feed_mm_min:g}을 넘습니다.")
    if request.spindle_speed_rpm > limits.max_spindle_rpm:
        problems.append(f"스핀들 {request.spindle_speed_rpm:g} rpm이 상한 {limits.max_spindle_rpm:g}을 넘습니다.")
    if len(request.targets) > limits.max_targets:
        problems.append(f"경로점이 {len(request.targets)}개로 상한 {limits.max_targets}개를 넘습니다.")
    if math.dist(request.tool_direction, VERTICAL_TOOL) > 1e-3:
        problems.append("지금은 공구가 수직 아래(0, 0, -1)인 경로만 받습니다.")
    if request.path_length_mm() < 0.01:
        problems.append("경로 길이가 0입니다.")
    outside = [target.target_id for target in request.targets if not _inside(target.position, limits)]
    if outside:
        problems.append(
            f"작업 범위 X {limits.x_min_mm:g}~{limits.x_max_mm:g}, Y {limits.y_min_mm:g}~{limits.y_max_mm:g}, "
            f"Z {limits.z_min_mm:g}~{limits.z_max_mm:g} mm를 벗어난 점이 {len(outside)}개 있습니다: {', '.join(outside[:5])}"
        )
    return problems


def _inside(position: list[float], limits: UnistLimits, tolerance: float = 1e-3) -> bool:
    ranges = ((limits.x_min_mm, limits.x_max_mm), (limits.y_min_mm, limits.y_max_mm), (limits.z_min_mm, limits.z_max_mm))
    return all(low - tolerance <= value <= high + tolerance for value, (low, high) in zip(position, ranges))


def result_from_job(request: TaskExecutionRequest, **values: Any) -> TaskResultArtifact:
    return TaskResultArtifact(
        request_id=request.request_id, global_task_id=request.global_task_id, path_id=request.path_id,
        execution_mode=request.execution_mode, feed_rate_mm_min=request.feed_rate_mm_min,
        spindle_speed_rpm=request.spindle_speed_rpm, path_length_mm=round(request.path_length_mm(), 3),
        planned_seconds=round(request.estimated_seconds(), 2), **values,
    )
