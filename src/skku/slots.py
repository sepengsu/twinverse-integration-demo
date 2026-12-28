"""슬롯 밀링 G-code를 만듭니다. 비워 둔 조건은 시편 크기와 로봇팔이 닿는 범위를 보고 정합니다.

만들 수 없으면 G-code 대신 이유와, 어떤 값이면 되는지(suggestion)를 돌려줍니다. 바꿀지는 Supervisor와 사용자가 정합니다.
다 만든 G-code는 measure.py로 다시 읽어 재고, 요청과 다르면 내보내지 않습니다.
갠트리는 지금 자리에 두고 로봇팔만 움직이므로 M62를 넣지 않습니다. 스핀들은 사람이 켜고 끕니다.
"""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import Field

from skku.gcode import NEAR_Z, PLUNGE_FEED, SAFE_Z, Z_FEED, split, word
from skku.measure import measure
from skku.models import RobotContract
from skku.reach import Area, Specimen, check_specimen, reach_outline


WALL = 3.0         # 슬롯 사이와 시편 가장자리에 남기는 최소 두께(mm)
FLOOR = 1.0        # 슬롯 바닥에 남기는 최소 두께(mm)
LIFT = 10.0        # 시험용 G-code를 시편 위로 띄우는 높이(mm)
STEP_DOWN = 0.2    # 한 번에 깎는 깊이를 아무도 정하지 않았을 때(mm)
USUAL_LENGTH = 60.0
UNIST_TOOL = 6.0   # UNIST 프로그램의 기본 엔드밀 지름(mm)
HERE = (0.0, 0.0, 0.0)

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class SlotInput(RobotContract):
    """슬롯 조건(mm). 비운 칸은 성균관대가 정합니다. 길이는 양 끝의 둥근 부분까지이고, direction은 뻗는 방향으로 x는 앞뒤, y는 좌우입니다.

    center는 슬롯 전체의 가운데를 둘 자리입니다. 비우면 로봇팔이 닿는 곳의 가운데에 둡니다.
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
    outline: list[list[float]] = Field(default_factory=list)          # 로봇팔이 닿는 곳. reach_outline과 같습니다
    seconds: float = 0.0
    joint_margin_deg: float | None = None
    gcode: str = ""
    lifted_gcode: str = ""                                            # 시편 위로 LIFT만큼 띄운 시험용


def plan_slots(request: SlotRequest) -> SlotPlan:
    job, specimen = request.input, request.input.specimen
    tool, width, deepest = job.tool_diameter_mm, job.slot_width_mm or job.tool_diameter_mm, specimen.thickness_mm - FLOOR
    base = {"request_id": request.request_id, "global_task_id": request.global_task_id, "plan_id": f"SLOT-{request.global_task_id}"}

    def refuse(message: str, **suggestion: float | str) -> SlotPlan:
        outline = reach_outline(specimen, depth_mm=min(job.depth_mm, deepest), lift_mm=LIFT)
        return SlotPlan(**base, possible=False, message=message, suggestion=suggestion, input=job, outline=outline)

    if width < tool:
        return refuse(f"폭 최소 {tool:g} mm (엔드밀 지름)", slot_width_mm=tool)
    if job.depth_mm > deepest:
        return refuse(f"깊이 최대 {deepest:g} mm (시편 두께 {specimen.thickness_mm:g} mm)", depth_mm=deepest)

    # 뒤쪽 모서리에 가까울수록 앞으로 더 닿으므로, 시편 전체로 안 되면 왼쪽 일부에서 다시 찾습니다.
    rooms = [_room(specimen, width, tool, job.depth_mm, share) for share in (1.0, 0.6, 0.3)]
    places = [(room, way) for room in rooms if room for way in ([job.direction] if job.direction else ["y", "x"])]
    tries = [(room, _fit(job, width, room, way)) for room, way in places]
    if not tries:
        return refuse("시편이 로봇팔 도달 범위 밖")
    room, layout = next(((room, found) for room, found in tries if isinstance(found, SlotInput)), (None, None))
    if layout is None:
        # 한 칸만 바꾸면 정말로 만들 수 있는 제안 중 요청한 값에서 가장 덜 바뀌는 것을 고릅니다.
        works = [(min(value / getattr(job, key), getattr(job, key) / value), value, key) for key, value in {found for _, found in tries}
                 if any(isinstance(_fit(job.model_copy(update={key: value}), width, room, way), SlotInput) for room, way in places)]
        if not works:
            return refuse("슬롯 수, 길이, 간격을 함께 만족하는 배치 없음")
        _, value, key = max(works)
        why = {"length_mm": f"길이 최대 {value:g} mm (로봇팔 도달 한계)",
               "slot_count": f"슬롯 최대 {value:g}개 (로봇팔 도달 한계)",
               "pitch_mm": f"간격 {value:g} mm 필요 (슬롯 {job.slot_count}개 기준)",
               "center_x_mm": f"중심 X 한계 {value:g} mm (가장자리 {WALL:g} mm 여유, 로봇팔 도달 한계)",
               "center_y_mm": f"중심 Y 한계 {value:g} mm (가장자리 {WALL:g} mm 여유, 로봇팔 도달 한계)"}[key]
        return refuse(why, **{key: value})

    slots = _lines(layout, room)
    levels = split(0.0, layout.depth_mm, layout.step_down_mm)[1:]
    side = (width - tool) / 2
    points, marks = _path(slots, layout.direction, [-level for level in levels], split(-side, side, tool / 2) if side else [0.0], layout.feed_rate_mm_min)
    xs, ys = [point[0] for point in points[1:-1]], [point[1] for point in points[1:-1]]
    report = check_specimen(specimen, (min(xs), max(max(xs), min(xs) + 0.1), min(ys), max(max(ys), min(ys) + 0.1)), gantry=HERE, depth_mm=layout.depth_mm, lift_mm=LIFT)
    if report.verdict != "full":
        return refuse(report.message)
    title = f"슬롯 {layout.slot_count}개, 엔드밀 {tool:g} mm, 깊이 {layout.depth_mm:g} mm"
    gcode = _text(title, points, marks, 0.0)
    measured, wrong = _look_again(gcode, layout)
    if wrong:
        return refuse(f"G-code 실측 불일치: {', '.join(wrong)}")
    decided = [name for name in SlotInput.model_fields if getattr(job, name) is None and name not in ("specimen", "slot_width_mm", "center_x_mm", "center_y_mm")]
    notes = [] if tool == UNIST_TOOL else [f"UNIST 공구 설정을 {tool:g} mm로 변경 (기본 {UNIST_TOOL:g} mm)"]
    return SlotPlan(
        **base, possible=True, message=f"{title}, 관절 여유 {report.joint_margin_deg:g}도",
        input=layout, decided=decided, notes=notes, measured=measured, slots=slots, outline=reach_outline(specimen, depth_mm=layout.depth_mm, lift_mm=LIFT),
        seconds=round(sum(math.dist(a[:3], b[:3]) / b[3] * 60 for a, b in zip(points, points[1:])), 1), joint_margin_deg=report.joint_margin_deg,
        gcode=gcode, lifted_gcode=_text(f"시험용 {LIFT:g} mm 위, {title}", points, marks, LIFT),
    )


def _look_again(gcode: str, job: SlotInput) -> tuple[dict[str, float], list[str]]:
    """G-code가 실제로 깎는 모양을 재서 요청과 비교합니다. 다른 점이 있으면 함께 돌려줍니다."""
    slots, wrong = measure(gcode, job.tool_diameter_mm, job.specimen)
    if not slots:
        return {}, ["깎이는 곳이 없습니다"]
    long, across = ("x", "y") if job.direction == "x" else ("y", "x")
    slots.sort(key=lambda slot: slot[f"{across}_from"])
    specimen = {"x": job.specimen.length_mm, "y": job.specimen.width_mm}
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
    size["thinnest_wall_mm"] = [b[f"{across}_from"] - a[f"{across}_to"] for a, b in zip(slots, slots[1:])]
    size["nearest_edge_mm"] = [gap for slot in slots for axis, end in specimen.items() for gap in (slot[f"{axis}_from"], end - slot[f"{axis}_to"])]
    measured = {key: round(min(values), 2) for key, values in size.items() if values}
    for axis in "xy":
        measured[f"center_{axis}_mm"] = round((min(slot[f"{axis}_from"] for slot in slots) + max(slot[f"{axis}_to"] for slot in slots)) / 2, 2)
    return measured, wrong


def _room(specimen: Specimen, width: float, tool: float, depth: float, share: float) -> Area | None:
    """공구 가운데가 다녀도 되는 네모. 로봇팔이 닿고, 시편 가장자리에 WALL만큼 남는 곳입니다."""
    area = check_specimen(specimen, (0.0, specimen.length_mm, 0.0, specimen.width_mm * share), gantry=HERE, depth_mm=depth, lift_mm=LIFT).area_mm
    if area is None:
        return None
    edge, side = WALL + width / 2, (width - tool) / 2
    room = (max(edge, area[0] + side), min(specimen.length_mm - edge, area[1] - side), max(edge, area[2] + side), min(specimen.width_mm - edge, area[3] - side))
    return room if room[0] < room[1] and room[2] < room[3] else None


def _fit(job: SlotInput, width: float, room: Area, way: str) -> SlotInput | tuple[str, float]:
    """네모 안에 들어가면 빈칸을 채운 조건을, 아니면 (바꿀 칸, 되는 값)을 돌려줍니다."""
    long, across = (room[1] - room[0], room[3] - room[2]) if way == "x" else (room[3] - room[2], room[1] - room[0])
    longest = math.floor(long + job.tool_diameter_mm)
    if job.length_mm and job.length_mm > longest:
        return "length_mm", longest
    closest, gaps = width + WALL, max(1, job.slot_count - 1)
    if job.slot_count > 1 and gaps * closest > across:
        return "slot_count", math.floor(across / closest) + 1
    if job.pitch_mm and job.slot_count > 1 and not closest <= job.pitch_mm <= across / gaps:
        return "pitch_mm", closest if job.pitch_mm < closest else math.floor(across / gaps * 2) / 2
    pitch = job.pitch_mm or math.floor(min(max(2 * width, closest), across / gaps) * 2) / 2
    length = max(job.length_mm or min(USUAL_LENGTH, longest), job.tool_diameter_mm)
    # 가운데 자리를 정해 주면, 슬롯 전체가 네모 안에 남는지 봅니다.
    spread = {way: length - job.tool_diameter_mm, "y" if way == "x" else "x": (job.slot_count - 1) * pitch}
    for axis, low, high in (("x", room[0], room[1]), ("y", room[2], room[3])):
        wanted, first, last = getattr(job, f"center_{axis}_mm"), low + spread[axis] / 2, high - spread[axis] / 2
        if wanted is not None and not first - 1e-6 <= wanted <= last + 1e-6:
            return f"center_{axis}_mm", math.ceil(first * 2) / 2 if wanted < first else math.floor(last * 2) / 2
    return job.model_copy(update={
        "direction": way, "slot_width_mm": width, "step_down_mm": min(job.step_down_mm or STEP_DOWN, job.depth_mm),
        "length_mm": length, "pitch_mm": pitch,
    })


def _lines(job: SlotInput, room: Area) -> list[list[float]]:
    """슬롯을 정해 준 자리나 네모 한가운데에 나란히 놓습니다."""
    x, y = job.center_x_mm or (room[0] + room[1]) / 2, job.center_y_mm or (room[2] + room[3]) / 2
    offsets = [(index - (job.slot_count - 1) / 2) * job.pitch_mm for index in range(job.slot_count)]
    half = (job.length_mm - job.tool_diameter_mm) / 2
    lines = [(x - half, y + at, x + half, y + at) if job.direction == "x" else (x + at, y - half, x + at, y + half) for at in offsets]
    return [[round(value, 2) for value in line] for line in lines]


def _path(slots: list[list[float]], way: str, levels: list[float], sides: list[float], feed: float) -> tuple[list[list[float]], dict[int, str]]:
    """모서리 위로 곧장 올라감 → 슬롯마다 조금씩 내려가며 왕복 → 모서리 위로 돌아옴. marks는 G-code에 적을 설명입니다."""
    points, marks = [[0.0, 0.0, SAFE_Z, Z_FEED]], {0: "지금 자리에서 위로"}

    def go(x: float, y: float, z: float, speed: float) -> None:
        points.append([round(x, 4), round(y, 4), round(z, 4), speed])

    for number, (x0, y0, x1, y1) in enumerate(slots, start=1):
        marks[len(points)] = f"슬롯 {number}"
        ends, at_end, last = ((x0, y0), (x1, y1)), 0, None
        for depth, z in enumerate(levels):
            # 깊이마다 옆으로 옮기는 순서를 뒤집어, 내려갈 때는 언제나 그 자리에서 곧장 내려갑니다.
            for side in sides[::-1] if depth % 2 else sides:
                (ax, ay), (bx, by) = ((x + (0 if way == "x" else side), y + (side if way == "x" else 0)) for x, y in (ends[at_end], ends[1 - at_end]))
                if last is None:
                    go(ax, ay, SAFE_Z, feed)
                    go(ax, ay, NEAR_Z, Z_FEED)
                go(ax, ay, z, feed if z == last else PLUNGE_FEED)
                go(bx, by, z, feed)
                at_end, last = 1 - at_end, z
        go(points[-1][0], points[-1][1], SAFE_Z, Z_FEED)
    marks[len(points)] = "처음 자리 위로"
    go(0.0, 0.0, SAFE_Z, feed)
    return points, marks


def _text(title: str, points: list[list[float]], marks: dict[int, str], lift: float) -> str:
    """UNIST 예시처럼 바뀐 축만 적습니다."""
    lines, last = ["%", "G21 G90 G94 G17", f"({title})"], [None, None, None]
    for index, (x, y, z, feed) in enumerate(points):
        if index in marks:
            lines.append(f"({marks[index]})")
        axes = [f"{name}{word(value)}" for name, value, before in zip("XYZ", (x, y, z + lift), last) if value != before]
        last = [x, y, z + lift]
        if axes:
            lines.append(" ".join(["G01", *axes, f"F{word(feed)}"]))
    return "\n".join([*lines, "M30", "%"])
