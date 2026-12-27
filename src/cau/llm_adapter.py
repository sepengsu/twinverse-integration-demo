"""중앙대 LLM Agent에 물어보고, 답의 표에서 회전수와 이송속도를 읽습니다.

중앙대 Agent는 고치지 않습니다. 주소(CAU_LLM_TARGET)로 thread_id와 message를 보내고 messages, metadata, table을 받습니다.
중앙대 Agent가 파이썬 함수면 cau_http_server.py가 그 주소를 열어 줍니다.
표의 열 이름을 알아보지 못하면 아래 NAMES에 그 이름을 더합니다.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

import httpx

from agent_shared.config import CauLlmConfig
from cau.backend import CauBackendError
from cau.contracts import (
    EquipmentSelectionArtifact,
    EquipmentSelectionRequest,
    OperationStep,
    ProcessInformationArtifact,
    ProcessInformationRequest,
    ProcessPlanArtifact,
    ProcessPlanningRequest,
)


SPINDLE, FEED = "spindle_speed_rpm", "feed_rate_mm_min"
# 표의 열 이름. 띄어쓰기, 밑줄, 대소문자, 괄호 안의 단위는 빼고 적습니다.
NAMES = {
    SPINDLE: ("spindlespeedrpm", "spindlespeed", "spindle", "rpm", "n", "s", "주축회전수", "스핀들속도", "스핀들회전수", "스핀들", "회전수"),
    FEED: ("feedratemmmin", "feedrate", "feedspeed", "tablefeed", "vf", "feed", "f", "이송속도", "이송"),
}
# 단위가 적혀 있는데 아래와 다르면 쓰지 않습니다. mm/tooth 값을 mm/min으로 읽으면 안 됩니다.
UNITS = {SPINDLE: ("rpm", "revmin", "rmin", "min1"), FEED: ("mmmin", "mmpermin")}
# 이 이름들은 날당·회전당 이송일 수도 있어, 단위가 함께 적혀 있을 때만 씁니다.
NEEDS_UNIT = ("feed", "f", "이송", "n", "s")


class LlmCauBackend:
    def __init__(self, config: CauLlmConfig) -> None:
        self.config = config

    async def create_process_plan(self, request: ProcessPlanningRequest) -> ProcessPlanArtifact:
        answer = await self._ask(request.global_task_id, build_message(request))
        rows = table_rows(answer.get("table"))
        found = [conditions for row in rows if (conditions := read_conditions(row))]
        if not found:
            names = ", ".join(dict.fromkeys(str(key) for row in rows for key in row)) or "표 없음"
            raise CauBackendError(f"중앙대 응답에서 스핀들 회전수와 이송속도를 찾지 못했습니다. 받은 열: {names} (src/cau/llm_adapter.py의 NAMES에 더하면 읽습니다)")
        # 여러 줄이면 장비 한계 안에 드는 첫 줄을 씁니다.
        limits = request.constraints.get("equipment_limits") or {}
        most = {SPINDLE: limits.get("max_spindle_rpm", math.inf), FEED: limits.get("max_feed_mm_min", math.inf)}
        chosen = next((item for item in found if all(item[key] <= most[key] for key in most)), found[0])
        machine = request.requested_machine_id or "Machine_01"
        return ProcessPlanArtifact(
            request_id=request.request_id, global_task_id=request.global_task_id, plan_id=f"PP-{request.global_task_id}",
            part_id=request.part_id, machine_id=machine, deterministic=False,
            operations=[OperationStep(
                operation_id="OP-001", name="machining", sequence=1, part_id=request.part_id, resource_id=machine,
                description=last_text(answer.get("messages"))[:500], estimated_duration_seconds=0,
                parameters={**chosen, "source": "중앙대 LLM Agent", "candidates": len(found)},
            )],
        )

    async def select_equipment(self, request: EquipmentSelectionRequest) -> EquipmentSelectionArtifact:
        raise CauBackendError("중앙대 LLM 연결은 process_planning만 지원합니다.")

    async def get_process_information(self, request: ProcessInformationRequest) -> ProcessInformationArtifact:
        raise CauBackendError("중앙대 LLM 연결은 process_planning만 지원합니다.")

    async def _ask(self, thread_id: str, message: str) -> Mapping[str, Any]:
        url = self.config.target
        try:
            async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                response = await client.post(url, json={"thread_id": thread_id, "message": message})
        except httpx.ConnectError as exc:
            raise CauBackendError(f"중앙대 PC에서 중앙대 Agent가 켜져 있지 않습니다({url}).") from exc
        except httpx.HTTPError as exc:
            raise CauBackendError(f"중앙대 Agent가 답하지 않았습니다({url}): {type(exc).__name__} {exc}") from exc
        if response.is_error:
            raise CauBackendError(f"중앙대 Agent가 {response.status_code} 오류로 답했습니다: {response.text[:300]}")
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if not isinstance(answer, Mapping):
            raise CauBackendError(f"중앙대 응답은 messages, metadata, table이 든 JSON이어야 합니다: {response.text[:300]}")
        return answer


def build_message(request: ProcessPlanningRequest) -> str:
    """중앙대 Agent에 보내는 질문. 장비 한계를 함께 알려 범위 안의 조건을 요청합니다."""
    limits = request.constraints.get("equipment_limits") or {}
    lines = [
        str(request.constraints.get("goal") or "가공 조건을 추천해 주세요."),
        f"부품: {request.part_id}",
        f"재질: {request.material}" if request.material else "",
        "스핀들 회전수(rpm)와 이송속도(mm/min)를 표로 추천해 주세요.",
        f"장비 한계: 스핀들 {limits['max_spindle_rpm']:g} rpm 이하, 이송 {limits['max_feed_mm_min']:g} mm/min 이하" if limits else "",
    ]
    return "\n".join(line for line in lines if line)


def read_conditions(row: Mapping[str, Any]) -> dict[str, float]:
    """표 한 줄에서 회전수와 이송속도를 찾습니다. 둘 중 하나라도 없으면 빈 사전입니다."""
    found: dict[str, float] = {}
    for label, value in row.items():
        name, unit = _split_unit(str(label))
        number, value_unit = _number(value)
        unit = unit or value_unit
        field = next((item for item, names in NAMES.items() if name in names), None)
        if field is None or number is None or (unit not in UNITS[field] if unit else name in NEEDS_UNIT):
            continue
        found.setdefault(field, number)
    return found if found.get(SPINDLE, 0) > 0 and found.get(FEED, 0) > 0 else {}


def table_rows(table: Any) -> list[dict[str, Any]]:
    """표가 어떤 모양으로 와도 {열: 값} 목록으로 맞춥니다."""
    if isinstance(table, str):
        text = table.strip()
        if text.startswith(("[", "{")):
            try:
                return table_rows(json.loads(text))
            except ValueError:
                return []
        return _markdown_rows(text)
    if isinstance(table, Mapping):
        columns, body = table.get("columns") or table.get("headers"), table.get("rows") or table.get("data")
        if isinstance(columns, list) and isinstance(body, list):
            return [dict(row) if isinstance(row, Mapping) else dict(zip(map(str, columns), row)) for row in body if isinstance(row, (Mapping, list, tuple))]
        if isinstance(body, list):
            return table_rows(body)
        if table and all(isinstance(value, list) for value in table.values()):
            return [dict(zip(table.keys(), values)) for values in zip(*table.values())]
        return [dict(table)] if table else []
    if isinstance(table, list) and table:
        if isinstance(table[0], Mapping):
            return [dict(row) for row in table if isinstance(row, Mapping)]
        if isinstance(table[0], (list, tuple)):
            return [dict(zip(map(str, table[0]), row)) for row in table[1:] if isinstance(row, (list, tuple))]
    return []


def last_text(messages: Any) -> str:
    items = messages if isinstance(messages, list) else [messages]
    for item in reversed(items):
        content = item.get("content") if isinstance(item, Mapping) else item
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _split_unit(label: str) -> tuple[str, str]:
    """"Feed rate (mm/min)" → ("feedrate", "mmmin")"""
    match = re.search(r"[(\[]([^)\]]*)[)\]]", label)
    return (_plain(label[:match.start()]), _plain(match.group(1))) if match else (_plain(label), "")


def _plain(text: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", text.lower())


def _number(value: Any) -> tuple[float | None, str]:
    """"1,200 mm/min" → (1200.0, "mmmin"). 범위(400~600)처럼 하나로 정할 수 없는 값은 쓰지 않습니다."""
    if isinstance(value, bool):
        return None, ""
    if isinstance(value, (int, float)):
        return (float(value), "") if math.isfinite(value) else (None, "")
    match = re.fullmatch(r"\s*([-+]?\d[\d,]*(?:\.\d+)?)\s*([^\d~–]*)", str(value))
    return (float(match.group(1).replace(",", "")), _plain(match.group(2))) if match else (None, "")


def _markdown_rows(text: str) -> list[dict[str, Any]]:
    lines = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in text.splitlines() if "|" in line]
    lines = [cells for cells in lines if not all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells)]
    return [dict(zip(lines[0], cells)) for cells in lines[1:]] if len(lines) > 1 else []
