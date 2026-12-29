"""슬롯 밀링 G-code를 만듭니다. 2026-12-29에 UNIST에서 실제로 깎은 G-code(O4001)의 방식을 따릅니다.

X는 갠트리가(M62), Y는 로봇팔이(M60), 높이는 언제나 갠트리가 움직이고, 한 번에 한 축만 갑니다.
좌우로 파는 홈은 길이를 정하지 않으면 판 밖에서 내려가 반대쪽 밖까지 가로지릅니다. 판의 고정용 구멍은 피합니다.
만들 수 없으면 G-code 대신 이유와, 어떤 값이면 되는지(suggestion)를 돌려줍니다. 바꿀지는 Supervisor와 사용자가 정합니다.
다 만든 G-code는 measure.py로 다시 읽어 재고, 요청과 다르면 내보내지 않습니다.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from skku.gcode import split
from skku.measure import hole_gap, measure
from skku.models import RobotContract
from skku.reach import Area, Specimen, axis_area, side_margin


WALL = 3.0           # 슬롯 사이, 시편 가장자리, 구멍 둘레에 남기는 최소 두께(mm)
FLOOR = 1.0          # 슬롯 바닥에 남기는 최소 두께(mm)
LIFT = 10.0          # 시험용 G-code를 위로 올리는 높이(mm)
STEP_DOWN = 0.2      # 한 번에 깎는 깊이를 아무도 정하지 않았을 때(mm)
USUAL_PITCH = 12.0   # 간격을 아무도 정하지 않았을 때(mm)
USUAL_LENGTH = 60.0  # 앞뒤로 파는 홈의 길이를 아무도 정하지 않았을 때(mm)
# O4001의 값입니다. 가로지를 때 판 밖으로 나가는 거리, 시작하고 끝낼 때의 높이, 옮겨 갈 때와 높이를 바꿀 때의 속도(mm/min)
OUT, SAFE_Z, MOVE_FEED, Z_FEED = 10.0, 10.0, 600.0, 120.0
CLEAR_Z = 2.0        # 다음 홈으로 옮겨 갈 때의 높이(mm)
PLUNGE_FEED = 60.0   # 판 안에서 곧장 파고들 때의 속도(mm/min)

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Point = tuple[float, float, float, float]  # X, Y, Z와 그 자리까지 가는 속도


class SlotInput(RobotContract):
    """슬롯 조건(mm). 비운 칸은 성균관대가 정합니다. 길이는 양 끝의 둥근 부분까지이고, direction은 뻗는 방향으로 x는 앞뒤, y는 좌우입니다.

    길이가 판의 폭과 같으면 좌우로 가로지르는 홈입니다. center는 슬롯 전체의 가운데를 둘 자리이고, 비우면 판 가운데에 가장 가까운 곳에 둡니다.
    """

    tool_diameter_mm: Annotated[Positive, Field(le=20)]
    slot_count: int = Field(ge=1, le=50)
    depth_mm: Positive
    feed_rate_mm_min: Positive
    spindle_speed_rpm: Positive
    step_down_mm: Positive | None = None
    slot_width_mm: Positive | None = None
    length_mm: Positive | None = None
    pitch_mm: Positive | None = None
    direction: Literal["x", "y"] | None = None
    center_x_mm: Positive | None = None
    center_y_mm: Positive | None = None
    specimen: Specimen = Field(default_factory=Specimen)


class SlotRequest(RobotContract):
    schema_version: Literal["1.0"] = "1.0"
    request_id: str = Field(min_length=1)
    global_task_id: str = Field(min_length=1)
    capability: Literal["slot_milling"] = "slot_milling"
    message: str = ""  # Supervisor가 건넨 말. 계산에는 input만 씁니다.
    input: SlotInput
    execution_mode: Literal["plan_only"] = "plan_only"


class SlotPlan(RobotContract):
    schema_version: Literal["1.0"] = "1.0"
    artifact_type: Literal["slot_plan"] = "slot_plan"
    request_id: str
    global_task_id: str
    plan_id: str
    possible: bool
    message: str
    suggestion: dict[str, float | str] = Field(default_factory=dict)  # 이 값으로 바꾸면 만들 수 있습니다
    input: SlotInput                                                  # 빈칸을 채운 조건
    decided: list[str] = Field(default_factory=list)                  # 성균관대가 채운 칸
    notes: list[str] = Field(default_factory=list)                    # 사람이 확인할 것
    measured: dict[str, float] = Field(default_factory=dict)          # 다 만든 G-code를 다시 읽어 잰 값
    slots: list[list[float]] = Field(default_factory=list)            # 슬롯마다 가운데 선 [X0, Y0, X1, Y1]
    outline: list[list[float]] = Field(default_factory=list)          # 공구가 갈 수 있는 곳. Y마다 [Y, 시작하는 X, 끝나는 X]
    seconds: float = 0.0
    joint_margin_deg: float | None = None
    gcode: str = ""
    lifted_gcode: str = ""                                            # 같은 경로를 LIFT만큼 올린 시험용
    names: dict[str, str] = Field(default_factory=dict)               # 파일 이름. lifted는 시험용, real은 가공용


def plan_slots(request: SlotRequest) -> SlotPlan:
    job, specimen = request.input, request.input.specimen
    tool, width, deepest, area = job.tool_diameter_mm, job.slot_width_mm or job.tool_diameter_mm, specimen.thickness_mm - FLOOR, axis_area(specimen)
    base = {"request_id": request.request_id, "global_task_id": request.global_task_id, "plan_id": f"SLOT-{request.global_task_id}",
            "outline": [[specimen.width_mm * k / 20, max(0, area[0]), min(specimen.length_mm, area[1])] for k in range(21)] if area else []}

    def refuse(message: str, **suggestion: float | str) -> SlotPlan:
        return SlotPlan(**base, possible=False, message=message, suggestion=suggestion, input=job)

    if width < tool:
        return refuse(f"엔드밀이 {tool:g} mm라서 그보다 좁은 홈은 팔 수 없습니다. 폭을 {tool:g} mm로 하면 됩니다", slot_width_mm=tool)
    if job.depth_mm > deepest:
        return refuse(f"시편 두께가 {specimen.thickness_mm:g} mm라서 그 깊이로는 바닥이 남지 않습니다. {deepest:g} mm까지는 됩니다", depth_mm=deepest)
    if area is None or area[1] < WALL + width / 2:
        return refuse("시편이 갠트리와 로봇팔이 갈 수 있는 범위 밖에 있습니다")
    placed = _place(job, area)
    if placed is None:
        # 한 칸만 바꿔서 되는 값 중, 요청한 값에서 가장 덜 바뀌는 것을 제안합니다.
        works = [(max(value / getattr(job, key), getattr(job, key) / value), key, value) for key, value in _closest_changes(job, area)]
        if not works:
            return refuse("슬롯 수, 길이, 간격을 함께 만족하는 자리를 찾지 못했습니다")
        _, key, value = min(works)
        change = {"length_mm": f"길이는 {value:g} mm까지", "slot_count": f"슬롯은 {value:g}개까지", "pitch_mm": f"간격을 {value:g} mm로 하면",
                  "center_x_mm": f"중심 X를 {value:g} mm로 하면", "center_y_mm": f"중심 Y를 {value:g} mm로 하면"}[key]
        return refuse(f"판 크기와 고정용 구멍, 갠트리 이동 범위 때문에 그대로는 놓을 자리가 없습니다. {change} 됩니다", **{key: value})

    layout, lines = placed
    through = layout.length_mm == specimen.width_mm and layout.direction == "y"
    points, marks = _path(lines, layout, through)
    title = f"슬롯 {layout.slot_count} 개, 엔드밀 {tool:g} mm, 깊이 {layout.depth_mm:g} mm"
    notes = [f"UNIST에 꽂힌 공구가 {tool:g} mm인지 확인해 주세요"]
    if through:
        notes.append(f"공구가 판 좌우 {OUT:g} mm 밖까지 깊이 {layout.depth_mm:g} mm로 지나가니, 바이스 턱이 그보다 낮은지 확인해 주세요")
    # UNIST Agent는 파일만 받으므로 확인할 것도 파일에 적습니다. 내용이 똑같으면 새 파일로 치지 않아 만든 시각을 함께 적습니다.
    now = datetime.now()
    about, name = [f"{title}, {now:%Y-%m-%d %H:%M:%S}", *notes], f"slot{layout.slot_count}_depth{layout.depth_mm:g}mm_tool{tool:g}mm_{now:%m%d-%H%M%S}"
    gcode = _text(about, points, marks, 0.0, layout.spindle_speed_rpm)
    measured, wrong = _look_again(gcode, layout)
    if wrong:
        return refuse(f"만든 G-code를 다시 재 보니 요청과 달라서 내보내지 않았습니다. {', '.join(wrong)}")
    ends = [y for _, y, *_ in points]
    decided = [name for name in SlotInput.model_fields if getattr(job, name) is None and name not in ("specimen", "slot_width_mm", "center_x_mm", "center_y_mm")]
    half = tool / 2 if through else 0.0
    gap = f" {layout.pitch_mm:g} mm 간격으로" if layout.slot_count > 1 else ""
    reach = "판을 좌우로 끝까지 가로지릅니다" if through else f"{'좌우' if layout.direction == 'y' else '앞뒤'} 방향으로 {layout.length_mm:g} mm 길이입니다"
    passes = math.ceil(layout.depth_mm / layout.step_down_mm - 1e-9)
    message = (f"요청하신 슬롯 {layout.slot_count}개를 만들었습니다. 고정용 구멍을 피해{gap} 놓았고 {reach}. "
               + (f"깊이는 {layout.depth_mm / passes:.2g} mm씩 {passes}번에 나눠 깎습니다" if passes > 1 else "깊이는 한 번에 깎습니다"))
    return SlotPlan(
        **base, possible=True, message=message, input=layout, decided=decided, notes=notes, measured=measured,
        slots=[[x0, half, x1, specimen.width_mm - half] if through else [x0, y0, x1, y1] for x0, y0, x1, y1 in lines],
        seconds=round(sum(math.dist(a[:3], b[:3]) / b[3] * 60 for a, b in zip(points, points[1:])), 1),
        joint_margin_deg=round(min(side_margin(specimen, min(ends)), side_margin(specimen, max(ends))), 1),
        gcode=gcode, lifted_gcode=_text(about, points, marks, LIFT, layout.spindle_speed_rpm), names={"lifted": f"4002_{name}-test.nc", "real": f"4003_{name}.nc"},
    )


def _place(job: SlotInput, area: Area) -> tuple[SlotInput, list[Area]] | None:
    """빈칸을 채운 조건과, 슬롯마다 공구 가운데가 지나는 선. 판, 구멍, 움직일 수 있는 범위에 맞지 않으면 None입니다."""
    way, tool, width, plate = job.direction or "y", job.tool_diameter_mm, job.slot_width_mm or job.tool_diameter_mm, job.specimen
    size, edge = {"x": plate.length_mm, "y": plate.width_mm}, WALL + width / 2
    room = {"x": (max(edge, area[0]), min(size["x"] - edge, area[1])), "y": (max(edge, area[2]), min(size["y"] - edge, area[3]))}
    wanted, (low, high) = {"x": job.center_x_mm, "y": job.center_y_mm}, room[way]
    if way == "y" and (job.length_mm or size["y"]) == size["y"] and area[2] <= -OUT and area[3] >= size["y"] + OUT:
        length, start, end = size["y"], -OUT, size["y"] + OUT
        if wanted["y"] not in (None, size["y"] / 2):
            return None
    else:
        length = max(tool, job.length_mm or min(USUAL_LENGTH, math.floor(high - low + tool)))
        middle = wanted[way] or (low + high) / 2
        start, end = middle - (length - tool) / 2, middle + (length - tool) / 2
        if start < low - 1e-6 or end > high + 1e-6:
            return None

    def line(place: float) -> Area:
        return (place, start, place, end) if way == "y" else (start, place, end, place)

    def free(place: float) -> bool:
        return first <= place <= last and all(hole_gap(line(place), width, hole) >= WALL - 1e-6 for hole in plate.holes)

    across = "x" if way == "y" else "y"
    (first, last), closest = room[across], width + WALL
    usual = max(USUAL_PITCH, 2 * width)
    for pitch in [job.pitch_mm] if job.pitch_mm else [usual - k / 2 for k in range(int((usual - closest) * 2) + 1)]:
        if pitch < closest and job.slot_count > 1:
            continue
        span = (job.slot_count - 1) * pitch
        middles = [wanted[across]] if wanted[across] else sorted((k / 2 for k in range(int(size[across] * 2) + 1)), key=lambda at: abs(at - size[across] / 2))
        for middle in middles:
            places = [round(middle - span / 2 + index * pitch, 3) for index in range(job.slot_count)]
            if first <= places[0] and places[-1] <= last and all(map(free, places)):
                filled = {"direction": way, "slot_width_mm": width, "length_mm": length, "pitch_mm": pitch, "step_down_mm": min(job.step_down_mm or STEP_DOWN, job.depth_mm)}
                return job.model_copy(update=filled), [line(place) for place in places]
    return None


def _closest_changes(job: SlotInput, area: Area) -> Iterator[tuple[str, float]]:
    """요청한 칸마다, 그 칸만 바꿔서 만들 수 있는 가장 가까운 값"""
    plate, width = job.specimen, job.slot_width_mm or job.tool_diameter_mm
    steps = [k / 2 for k in range(1, int(max(plate.length_mm, plate.width_mm) * 2) + 1)]
    choices = {
        "slot_count": range(min(job.slot_count - 1, int(plate.length_mm / (width + WALL)) + 1), 0, -1), "pitch_mm": [step for step in steps if step >= width + WALL],
        "length_mm": [step for step in steps if step % 1 == 0 and step >= job.tool_diameter_mm], "center_x_mm": steps, "center_y_mm": steps,
    }
    for key, values in choices.items():
        asked = getattr(job, key)
        if asked and not (key == "slot_count" and asked == 1):
            for value in sorted(values, key=lambda value: abs(value - asked)):
                if _place(job.model_copy(update={key: value}), area):
                    yield key, value
                    break


def _path(lines: list[Area], job: SlotInput, through: bool) -> tuple[list[Point], dict[int, str]]:
    """모서리 위로 감 → 홈마다 조금씩 내려가며 왕복 → 모서리 위로 돌아옴. 한 번에 한 축만 움직입니다. marks는 G-code에 적을 설명입니다."""
    at, points, marks = [0.0, 0.0, SAFE_Z], [(0.0, 0.0, SAFE_Z, MOVE_FEED)], {0: "원점 모서리 위로"}
    along, across = (1, 0) if job.direction == "y" else (0, 1)

    def go(axis: int, value: float, speed: float) -> None:
        if at[axis] != round(value, 4):
            at[axis] = round(value, 4)
            points.append((*at, speed))

    side = (job.slot_width_mm - job.tool_diameter_mm) / 2
    sides, levels = split(-side, side, job.tool_diameter_mm / 2) if side else [0.0], split(0.0, job.depth_mm, job.step_down_mm)[1:]
    plunge, near = Z_FEED if through else PLUNGE_FEED, 0  # near: 지금 서 있는 쪽의 끝
    for number, line in enumerate(lines, start=1):
        marks[len(points)] = f"슬롯 {number}"
        for depth, level in enumerate(levels):
            # 깊이마다 옆으로 옮기는 순서를 뒤집어, 내려갈 때는 언제나 그 자리에서 곧장 내려갑니다.
            for index, shift in enumerate(sides[::-1] if depth % 2 else sides):
                go(across, line[across] + shift, job.feed_rate_mm_min if depth or index else MOVE_FEED)
                go(along, line[along + 2 * near], MOVE_FEED)
                go(2, -level, plunge)
                near = 1 - near
                go(along, line[along + 2 * near], job.feed_rate_mm_min)
        go(2, CLEAR_Z if number < len(lines) else SAFE_Z, Z_FEED)
    marks[len(points)] = "원점 모서리 위로"
    go(1, 0.0, MOVE_FEED)
    go(0, 0.0, MOVE_FEED)
    return points, marks


def _text(about: list[str], points: list[Point], marks: dict[int, str], lift: float, spindle: float) -> str:
    """O4001처럼 적습니다. UNIST는 설명 안에서도 글자에 바로 붙은 숫자를 명령으로 읽으므로, 설명에는 언제나 띄어 씁니다."""
    kind = ["O4002", f"(시험용, 같은 경로를 {lift:g} mm 위로 지나가며 깎지 않음)", "(실제 스핀들은 꺼 둠)"] if lift else ["O4003", "(가공용, 실제로 깎음)", f"(실제 스핀들은 사람이 {spindle:g} rpm으로 켜고 끔)"]
    lines = ["%", "(TWINVERSE GENERATED ABSOLUTE)", *kind, *(f"({line})" for line in about), "G21", "G90", "G17", "M62"]
    arm, spinning = False, False
    for index, (x, y, z, speed) in enumerate(points):
        last = points[index - 1] if index else (x, y, z, speed)
        # X가 바뀌면 갠트리(M62), Y가 바뀌면 로봇팔(M60)로 넘깁니다. Z는 어느 쪽이든 갠트리가 움직입니다.
        turn = True if y != last[1] else False if x != last[0] else arm
        if turn != arm:
            lines += ["M63", "M60"] if turn else ["M61", "M62"]
            arm = turn
        if index in marks:
            lines.append(f"({marks[index]})")
        if z < 0 and not spinning:
            lines.append(f"S{spindle:g} M03")  # 트윈의 스핀들만 돕니다. 실제 스핀들은 사람이 켜고 끕니다.
            spinning = True
        lines.append(f"G01 X{x:g} Y{y:g} Z{round(z + lift, 4):g} F{speed:g}")
    return "\n".join([*lines, "M05", "M61" if arm else "M63", "M30", "%"])


def _look_again(gcode: str, job: SlotInput) -> tuple[dict[str, float], list[str]]:
    """G-code가 실제로 깎는 모양을 재서 요청과 비교합니다. 다른 점이 있으면 함께 돌려줍니다."""
    slots, wrong = measure(gcode, job.tool_diameter_mm, job.specimen)
    if not slots:
        return {}, ["깎이는 곳이 없습니다"]
    long, across = ("x", "y") if job.direction == "x" else ("y", "x")
    slots.sort(key=lambda slot: slot[f"{across}_from"])
    plate = {"x": job.specimen.length_mm, "y": job.specimen.width_mm}
    size = {
        "slot_count": [len(slots)],
        "slot_width_mm": [slot[f"{across}_to"] - slot[f"{across}_from"] for slot in slots],
        "length_mm": [slot[f"{long}_to"] - slot[f"{long}_from"] for slot in slots],
        "depth_mm": [slot["depth"] for slot in slots],
        "pitch_mm": [(b[f"{across}_from"] + b[f"{across}_to"] - a[f"{across}_from"] - a[f"{across}_to"]) / 2 for a, b in zip(slots, slots[1:])],
    }
    names = {"slot_count": "슬롯 수", "slot_width_mm": "슬롯 폭", "length_mm": "슬롯 길이", "depth_mm": "깊이", "pitch_mm": "간격"}
    for key, values in size.items():
        if off := [value for value in values if abs(value - getattr(job, key)) > 0.05]:
            wrong.append(f"{names[key]} 요청 {getattr(job, key):g}, 실측 {off[0]:g}")
    # 가로지르는 홈은 양 끝이 판의 가장자리와 만나는 것이 맞으므로, 나란한 쪽의 가장자리만 봅니다.
    axes = [across] if job.length_mm == plate[long] else ["x", "y"]
    size["thinnest_wall_mm"] = [b[f"{across}_from"] - a[f"{across}_to"] for a, b in zip(slots, slots[1:])]
    size["nearest_edge_mm"] = [gap for slot in slots for axis in axes for gap in (slot[f"{axis}_from"], plate[axis] - slot[f"{axis}_to"])]
    size["nearest_hole_mm"] = [slot["hole_gap"] for slot in slots if "hole_gap" in slot]
    for key, name in (("thinnest_wall_mm", "슬롯 사이"), ("nearest_edge_mm", "가장자리"), ("nearest_hole_mm", "고정용 구멍 둘레")):
        if size[key] and min(size[key]) < WALL - 0.05:
            wrong.append(f"{name} 여유 {min(size[key]):g} mm")
    measured = {key: round(min(values), 2) for key, values in size.items() if values}
    for axis in "xy":
        measured[f"center_{axis}_mm"] = round((min(slot[f"{axis}_from"] for slot in slots) + max(slot[f"{axis}_to"] for slot in slots)) / 2, 2)
    return measured, wrong
