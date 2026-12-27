"""중앙대 Plan B 데모. 외부 모델과 실측 DB 없이 AL6061 예시로만 동작합니다."""

from __future__ import annotations

import json
import argparse
import re
from collections import OrderedDict
from typing import Any
from uuid import uuid4

from cau.backend import CauBackendError
from cau.contracts import (
    CauReport, EquipmentCandidate, EquipmentSelectionArtifact, EquipmentSelectionRequest,
    ProcessInformationArtifact, ProcessInformationRequest,
    ProcessPlanArtifact, ProcessPlanningRequest,
)
from cau.demo_rules import Rules, parse_limits, resolve
from cau.plan_b import DEMO_SOURCE, FEED, LIMIT_LABELS, SPINDLE, build_message, demo_plan, violations

MACHINE = "unist_gantry_5axis"
CAPABILITIES = ["equipment_selection", "process_information", "process_planning"]
# 후보 ID, rpm, mm/min, 절입 깊이(mm), 가정한 Ra(µm). 가공 지령으로 사용하지 않습니다.
SAMPLES = (("A", 12000, 360, .10, .45), ("B", 12000, 480, .15, .65), ("C", 10000, 600, .20, .95))
FLUTES, WIDTH_MM = 2, 2
OBJECTIVES = {
    "quality": "표면 거칠기 Ra가 가장 작은 후보",
    "balanced": "Ra 개선도와 MRR 개선도 중 낮은 쪽이 가장 높은 후보",
    "productivity": "재료 제거율 MRR이 가장 큰 후보",
}


def _check_material(material: str, goal: str) -> None:
    """문장에 다른 재질이 명시되면 기본 AL6061 후보로 대체하지 않습니다."""
    known = re.findall(
        r"(?<![A-Za-z])(?:al(?:uminum)?|알루미늄|sus|aisi|scm|sks|sm|skd)\s*[- ]?\d{2,5}(?:[a-z]+)?(?:-t\d+)?"
        r"|스테인리스|강철|철강|구리|황동|티타늄|\b(?:steel|titanium|brass|copper)\b", goal, re.I | re.ASCII,
    )
    if labeled := re.search(r"(?:재질|소재)\s*[:=]\s*([가-힣a-zA-Z]+(?:\s*[- ]?\d+)?|\d+)", goal):
        known.append(labeled[1])
    allowed = {"AL6061", "6061", "ALUMINUM6061", "알루미늄6061"}
    if any(re.sub(r"[\s-]", "", value.upper()) not in allowed for value in [material, *known]):
        raise CauBackendError("합성 후보는 AL6061 재질에만 제공됩니다. 재질을 확인해 주세요.")


def _equipment(process: str, machine: str | None) -> EquipmentCandidate:
    if process.lower() not in {"machining", "milling", "face_milling", "밀링", "평면 가공"} or machine not in (MACHINE, None):
        raise CauBackendError("데모 장비 목록에는 UNIST 갠트리의 평면 가공 모의 환경만 있습니다.")
    return EquipmentCandidate(equipment_id=MACHINE, equipment_type="gantry_simulator",
                              reason="평면 경로를 검증하는 UNIST 가상 장비입니다. 실제 장비 적합성은 평가하지 않습니다.")


def _information(topic: str) -> str:
    if re.search("chip|칩|날당", topic, re.I):
        return "날당 이송량(mm/날)은 이송속도를 주축 회전수와 공구 날 수의 곱으로 나눈 값입니다."
    if re.search("절입|깊이|depth", topic, re.I):
        return "절입 깊이(mm)는 합성 후보의 제거율을 계산할 때 사용합니다. 트윈에 절입을 지시하지 않습니다."
    if re.search("mrr|제거율|생산성", topic, re.I):
        return "MRR(mm³/min)은 이송속도와 절입 깊이, 가공 폭을 곱한 값입니다."
    if re.search(r"\bra\b|거칠기|품질", topic, re.I | re.ASCII):
        return "표면 거칠기 Ra(µm)는 작을수록 매끄럽습니다. 이 데모의 Ra는 가정값입니다."
    return "AL6061 평면 가공 예시입니다. 2날 공구와 가공 폭 2 mm를 가정해 Ra와 MRR을 비교합니다."


def _optimize(rules: Rules) -> tuple[list[dict], dict[str, list[str]]]:
    rows = []
    excluded = {}
    for name, rpm, feed, depth, ra in SAMPLES:
        row = {
            "candidate": name, SPINDLE: rpm, FEED: feed, "depth_mm": depth,
            "chip_load_mm_tooth": round(feed / (rpm * FLUTES), 5), "ra_um": ra,
            "mrr_mm3_min": round(feed * depth * WIDTH_MM, 3),
        }
        rejected = violations(row, rules.limits)
        if rejected:
            excluded[name] = rejected
        else:
            rows.append(row)
    if not rows:
        raise CauBackendError(f"조건을 만족하는 데모 후보가 없습니다. {rules.summary()}")

    # 균형 기준은 필터 전 후보 3개의 범위를 사용하므로 제약이 바뀌어도 기준점이 같습니다.
    def balance(row: dict) -> float:
        roughness = [ra for _, _, _, _, ra in SAMPLES]
        removal = [feed * depth * WIDTH_MM for _, _, feed, depth, _ in SAMPLES]
        quality = (max(roughness) - row["ra_um"]) / (max(roughness) - min(roughness))
        production = (row["mrr_mm3_min"] - min(removal)) / (max(removal) - min(removal))
        return min(quality, production)

    scores = {"quality": lambda row: -row["ra_um"], "balanced": balance,
              "productivity": lambda row: row["mrr_mm3_min"]}
    return sorted(rows, key=scores[rules.objective], reverse=True), excluded


def _plan_b_options(fields: str) -> dict:
    """복합 메시지에서 Supervisor가 생성한 부품 정보와 숫자 필드만 분리합니다."""
    options = {}
    for line in fields.splitlines():
        label, sep, value = line.partition(": ")
        if not sep:
            if line == "조건 초기화":
                options["reset_constraints"] = True
            continue
        if label == "우선 기준":
            options["objective"] = value
        elif label == "장비 한계":
            options["equipment_limits"], _ = parse_limits(value)
        elif label in LIMIT_LABELS.values():
            key = next(k for k, v in LIMIT_LABELS.items() if v == label)
            try:
                options[key] = float(value)
            except ValueError as exc:
                raise CauBackendError(f"{label}에 숫자를 지정해 주세요.") from exc
    return options


def _route(goal: str) -> str:
    if re.search("장비|설비|equipment", goal, re.I) and not re.search("회전수|최적|조건|rpm|이하|이상", goal, re.I):
        return "equipment_selection"
    if re.search("정의|설명|무엇|무슨|뭐|조회|알려|정보|공식", goal) and not re.search(
        "추천|최적|이하|이상|최대|최소|우선|[<>≤≥]", goal
    ):
        return "process_information"
    return "process_planning"


class DemoAgent:
    """대화별로 최근 4회만 기억합니다. 이력은 서버를 재시작하면 사라집니다."""

    def __init__(self):
        self.sessions: OrderedDict[str, list[dict]] = OrderedDict()

    def ask(self, thread_id: str, message: str, *, capability: str | None = None,
            material: str | None = None, machine: str | None = None,
            process: str = "machining", constraints: dict | None = None) -> CauReport:
        if not all(isinstance(value, str) and value.strip() for value in (thread_id, message)):
            raise CauBackendError("thread_id와 message는 비어 있지 않은 문자열이어야 합니다.")
        history = self.sessions.get(thread_id, [])
        previous = history[-1]["metadata"] if history else {}
        options = dict(constraints or {})
        goal, separator, fields = message.partition("\n부품: ")
        if not capability:
            capability = "process_planning" if separator else _route(goal)
            if separator:
                options.update(_plan_b_options(fields))
                if found := re.search(r"^재질: (.+)$", fields, re.M):
                    material = found[1].strip()
        material = material or previous.get("material", "AL6061")
        if capability not in CAPABILITIES:
            raise CauBackendError("지원하지 않는 중앙대 기능입니다.")
        # 조회는 선택 기준과 사용자 제약을 바꾸지 않습니다. 실패한 요청은 이력에 저장하지 않습니다.
        rules = resolve(goal, options, previous) if capability == "process_planning" else resolve("", {}, previous)
        meta = {
            "demo": True, "engine": "rules", "source": DEMO_SOURCE, "capability": capability,
            "material": material, "objective": rules.objective, "user_limits": rules.user_limits,
            "equipment_limits": rules.equipment_limits, "applied_limits": rules.limits,
            "inherited_limits": rules.inherited, "limits_text": rules.summary(),
        }
        if "machine_id" in previous:
            meta["machine_id"] = previous["machine_id"]
        turn = [{"type": "human", "content": message}]
        table: dict[str, Any] = {}

        def record(name: str, instruction: str, result: Any) -> None:
            call = {"type": "tool_call", "id": uuid4().hex, "name": name, "args": {"instruction": instruction}}
            turn.append({"type": "ai", "content": "", "tool_calls": [call]})
            turn.append({"type": "tool", "name": name, "tool_call_id": call["id"],
                         "content": json.dumps(result, ensure_ascii=False)})

        if capability in ("equipment_selection", "process_planning"):
            equipment = _equipment(process, machine or previous.get("machine_id"))
            meta["machine_id"] = equipment.equipment_id
            meta["equipment"] = equipment.model_dump()
            record("graph_agent", f"{process} 작업을 모의 실행할 장비를 목록에서 찾아라.", equipment.model_dump())
            answer = f"{equipment.equipment_id} · {equipment.reason}"
        if capability in ("process_information", "process_planning"):
            topic = message if capability == "process_information" else "공정 개요"
            answer = _information(topic)
            record("retrieval_agent", f"{material}의 {topic}에 필요한 가공 변수를 조회하라.", answer)
        if capability == "process_planning":
            _check_material(material, goal)
            rows, excluded = _optimize(rules)
            choice = rows[0]
            chosen = choice["candidate"]
            reason = OBJECTIVES[rules.objective]
            meta.update(selected=chosen, reason=reason, flutes=FLUTES, width_mm=WIDTH_MM, excluded=excluded)
            table = {"columns": list(choice), "rows": rows}
            record("optimization_agent", f"{material}에 {rules.summary()} 조건을 적용해 {reason}를 선택하라.", table)
            answer = (f"AL6061 합성 후보 {chosen}를 선택했습니다. {reason}입니다. "
                      f"Ra {choice['ra_um']:g} µm, MRR {choice['mrr_mm3_min']:g} mm³/min입니다. "
                      "트윈 시뮬레이션 전용입니다.")
        turn.append({"type": "ai", "content": answer})
        history = [*history[-3:], {"messages": turn, "metadata": meta}]
        self.sessions[thread_id] = history
        self.sessions.move_to_end(thread_id)
        if len(self.sessions) > 128:
            self.sessions.popitem(last=False)
        return CauReport(thread_id=thread_id, messages=[m for h in history for m in h["messages"]], metadata=meta, table=table)


class DemoCauBackend:
    def __init__(self):
        self.agent = DemoAgent()

    async def create_process_plan(self, request: ProcessPlanningRequest) -> ProcessPlanArtifact:
        report = self.agent.ask(request.thread_id or request.global_task_id, build_message(request),
                                capability=request.capability, material=request.material,
                                machine=request.requested_machine_id, constraints=request.constraints)
        return demo_plan(request, report)

    async def select_equipment(self, request: EquipmentSelectionRequest) -> EquipmentSelectionArtifact:
        report = self.agent.ask(request.thread_id or request.global_task_id, f"{request.part_id}의 {request.process_type} 장비를 추천해 주세요.",
                                capability=request.capability, machine=request.constraints.get("machine_id"), process=request.process_type)
        return EquipmentSelectionArtifact(
            request_id=request.request_id, global_task_id=request.global_task_id, selection_id=f"EQ-{request.global_task_id}",
            selected_equipment=[EquipmentCandidate.model_validate(report.metadata["equipment"])], cau_report=report)

    async def get_process_information(self, request: ProcessInformationRequest) -> ProcessInformationArtifact:
        report = self.agent.ask(request.thread_id or request.global_task_id, request.topic, capability=request.capability)
        return ProcessInformationArtifact(
            request_id=request.request_id, global_task_id=request.global_task_id, information_id=f"INFO-{request.global_task_id}",
            supported_capabilities=CAPABILITIES, supported_processes=["face_milling"], supported_materials=["AL6061"],
            notes=[report.messages[-1]["content"], DEMO_SOURCE], cau_report=report)


_default_agent = DemoAgent()


def ask(thread_id: str, message: str) -> dict:
    """python -m cau.cau_http_server cau.demo_agent:ask 로 Plan B 단독 시험."""
    return _default_agent.ask(thread_id, message).model_dump(exclude={"thread_id"})


def main() -> int:
    parser = argparse.ArgumentParser(description="CAU 규칙 기반 데모. 장비나 외부 서버에 연결하지 않습니다.")
    parser.add_argument("questions", nargs="*", help="순서대로 처리할 질문. 생략하면 대화 모드로 시작합니다.")
    parser.add_argument("--example", action="store_true", help="장비 조회부터 제약 변경까지 예시를 실행합니다.")
    args = parser.parse_args()
    if args.example and args.questions:
        parser.error("예시 실행과 직접 입력 중 하나를 선택하세요.")
    questions = args.questions
    if args.example:
        questions = ["사용 가능한 장비를 알려줘", "MRR은 무엇인가요?",
                     "Ra 0.7 µm 이하에서 생산성을 최대로 해줘", "그 조건 그대로 다시 추천해줘",
                     "절입 깊이 0.1 mm 이하, 날당 이송량 0.015 mm/날 이하로 바꿔줘", "조건 초기화 후 생산성 우선"]
    agent = DemoAgent()
    print("CAU  |  AL6061 합성 데이터  |  LLM 없이 로컬 계산  |  장비 연결 없음")
    if not questions:
        print("예시   Ra 0.7 이하에서 생산성 우선으로 추천해줘\n/reset  대화 초기화    /quit  종료")
    index, failed = 0, False
    while True:
        if questions:
            if index >= len(questions):
                return int(failed)
            message = questions[index]
            index += 1
            print(f"\n> {message}")
        else:
            try:
                message = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                return 0
        if message in ("/quit", "종료"):
            return 0
        if message == "/reset":
            agent = DemoAgent()
            print("대화 이력과 사용자 조건을 지웠습니다.")
            continue
        if not message:
            continue
        try:
            report = agent.ask("local", message)
        except CauBackendError as exc:
            print(f"추천 보류  {exc}")
            failed = True
            continue
        print(report.messages[-1]["content"])
        if report.table:
            print("적용 조건  " + report.metadata["limits_text"])
            print("후보   rpm    mm/min   깊이(mm)   mm/날   Ra(µm)   MRR(mm³/min)")
            for row in report.table["rows"]:
                mark = "*" if row["candidate"] == report.metadata["selected"] else " "
                print(f"{mark} {row['candidate']}  {row[SPINDLE]:6}  {row[FEED]:6}     {row['depth_mm']:.2f}"
                      f"     {row['chip_load_mm_tooth']:.3f}    {row['ra_um']:.2f}       {row['mrr_mm3_min']:g}")
            for candidate, reasons in report.metadata["excluded"].items():
                print(f"제외 {candidate}  " + ", ".join(reasons))


if __name__ == "__main__":
    raise SystemExit(main())
