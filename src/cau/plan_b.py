"""중앙대 Plan B의 메시지 형식과 합성 후보표 변환. 모델이나 네트워크를 호출하지 않습니다."""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from cau.backend import CauBackendError
from cau.contracts import CauReport, OperationStep, ProcessPlanArtifact, ProcessPlanningRequest

SPINDLE, FEED = "spindle_speed_rpm", "feed_rate_mm_min"
DEMO_SOURCE = "중앙대 데모 (합성 데이터)"
LIMIT_LABELS = {
    "max_ra_um": "Ra 상한(µm)",
    "min_mrr_mm3_min": "MRR 하한(mm³/min)",
    "max_depth_mm": "절입 깊이 상한(mm)",
    "max_chip_load_mm_tooth": "날당 이송량 상한(mm/날)",
    "max_feed_mm_min": "이송속도 상한(mm/min)",
    "max_spindle_rpm": "스핀들 상한(rpm)",
}
LIMIT_COLUMNS = {
    "max_ra_um": "ra_um",
    "min_mrr_mm3_min": "mrr_mm3_min",
    "max_depth_mm": "depth_mm",
    "max_chip_load_mm_tooth": "chip_load_mm_tooth",
    "max_feed_mm_min": FEED,
    "max_spindle_rpm": SPINDLE,
}


def check_limit(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not 0 <= value < math.inf:
        raise CauBackendError(f"{key}에는 0 이상의 유한한 숫자가 필요합니다.")
    return float(value)


def violations(row: dict, limits: dict) -> list[str]:
    failures = []
    for key, value in limits.items():
        if key not in LIMIT_COLUMNS:
            raise CauBackendError(f"데모가 지원하지 않는 제약입니다. {key}")
        actual = check_limit(LIMIT_COLUMNS[key], row.get(LIMIT_COLUMNS[key]))
        bound = check_limit(key, value)
        lower = key.startswith("min_")
        if (lower and actual < bound) or (not lower and actual > bound):
            sign = "<" if lower else ">"
            failures.append(f"{LIMIT_LABELS[key]} 조건 위반 ({actual:g} {sign} {bound:g})")
    return failures


def last_text(messages: Any) -> str:
    items = messages if isinstance(messages, list) else [messages]
    for item in reversed(items):
        content = item.get("content") if isinstance(item, Mapping) else item
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def demo_plan(request: ProcessPlanningRequest, report: CauReport) -> ProcessPlanArtifact:
    """로컬 데모와 Plan B 시험 주소의 응답을 같은 공정계획으로 변환합니다."""
    rows = report.table.get("rows")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        raise CauBackendError("데모 응답에 가공 조건 후보표가 없습니다.")
    machine = report.metadata.get("machine_id")
    speeds = (rows[0].get(k) for k in (SPINDLE, FEED))
    if not machine or not report.messages or not all(type(v) in (int, float) and 0 < v < math.inf for v in speeds):
        raise CauBackendError("데모 응답의 장비, 최종 답변 또는 선택 조건이 누락되었습니다.")
    return ProcessPlanArtifact(
        request_id=request.request_id, global_task_id=request.global_task_id, plan_id=f"PP-{request.global_task_id}",
        part_id=request.part_id, machine_id=machine, cau_report=report,
        operations=[OperationStep(
            operation_id="OP-001", name="machining", sequence=1, part_id=request.part_id, resource_id=machine,
            estimated_duration_seconds=0, description=last_text(report.messages),
            parameters={**rows[0], "source": DEMO_SOURCE, "candidates": len(rows)},
        )],
    )


def build_message(request: ProcessPlanningRequest) -> str:
    """중앙대 Agent에 보내는 질문. 장비 한계를 함께 알려 범위 안의 조건을 요청합니다."""
    limits = request.constraints.get("equipment_limits", {})
    lines = [
        str(request.constraints.get("goal") or "가공 조건을 추천해 주세요."),
        f"부품: {request.part_id}",
        f"재질: {request.material}" if request.material else "",
        "스핀들 회전수(rpm)와 이송속도(mm/min)를 표로 추천해 주세요.",
        f"우선 기준: {request.constraints['objective']}" if request.constraints.get("objective") else "",
        "조건 초기화" if request.constraints.get("reset_constraints") is True else "",
    ]
    for key, label in LIMIT_LABELS.items():
        if key in request.constraints:
            lines.append(f"{label}: {check_limit(key, request.constraints[key])}")
    if not isinstance(limits, dict):
        raise CauBackendError("equipment_limits에는 장비 한계를 객체로 지정하세요.")
    bounds = []
    for key, label, unit in (("max_spindle_rpm", "스핀들", "rpm"), ("max_feed_mm_min", "이송", "mm/min"),
                             ("max_depth_mm", "절입 깊이", "mm"), ("max_chip_load_mm_tooth", "날당 이송량", "mm/날")):
        if key in limits:
            value = check_limit(key, limits[key])
            bounds.append(f"{label} {value:g} {unit} 이하")
    if bounds:
        lines.append("장비 한계: " + ", ".join(bounds))
    return "\n".join(line for line in lines if line)
