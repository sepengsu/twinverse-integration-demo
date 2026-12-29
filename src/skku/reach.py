"""시편의 위치와 크기를 받아 UNIST 갠트리 로봇으로 가공할 수 있는지 미리 계산합니다. 로봇이나 Unity 없이 계산만 합니다.

좌표는 G-code와 같습니다. 앞에서 로봇을 바라볼 때 시편 윗면의 왼쪽 위 모서리가 0이고, X는 앞으로(보는 사람 쪽),
Y는 오른쪽으로, Z는 위로 커집니다. 움직이는 방법도 G-code가 정합니다. M62가 있으면 로봇팔은 멈추고 갠트리만,
M60이 있으면 X와 Y는 로봇팔이 Z는 갠트리가, M 코드가 없으면 갠트리는 멈추고 로봇팔만 움직입니다.
시편을 잡은 바이스와 부딪히는지는 보지 않습니다.

    python -m skku.reach                     시편 윗면 전체
    python -m skku.reach --area 0 60 0 30    그중 60 x 30 mm
"""

from __future__ import annotations

import argparse
import math
from collections import Counter
from typing import Literal

from pydantic import Field

from skku.gcode import CUT_Z, SAFE_Z
from skku.models import RobotContract


Point = tuple[float, float, float]
Area = tuple[float, float, float, float]  # 가공할 네모 [X 시작, X 끝, Y 시작, Y 끝]
Heights = tuple[float, float]             # 공구가 내려가는 가장 낮은 Z와 올라가는 가장 높은 Z
Tool = Literal["mill", "grind"]

# ---- UNIST 값. 2026-12-28에 원본 프로젝트에서 읽었습니다. 바뀌면 여기만 고칩니다. ----
JOINTS = ("J1", "J2", "J3", "J4", "J5")
# J1은 Unity 씬(-11.8~20.2도)과 장비 프로그램(-20.2~11.8도)이 서로 반대라, 둘 다 허용하는 범위만 씁니다.
LOW = (-11.7773, -11.5052, -75.5362, -180.0, -90.0)
HIGH = (11.7773, 20.1533, 75.5362, 180.0, 90.0)
BASE, UPPER, ELBOW, FORE, TOOL_DOWN, TOOL_OUT = 270.0, 330.0, 80.0, 300.0, 166.447, 119.4  # 팔 치수(mm)
HOME: Point = (769.4, 0.0, -496.447)  # 관절이 모두 0도일 때의 공구 끝. 로봇 좌표도 X 앞, Y 오른쪽, Z 위입니다.
# 공구 기울기(도)와 공구 끝에서 시편에 닿는 점까지의 거리(mm). 밀링은 엔드밀을 세우고, 연삭은 디스크를 기울여 테두리로 닿습니다.
TOOLS: dict[str, tuple[float, Point]] = {"mill": (0.0, (-0.5, -1.0, -5.8)), "grind": (10.0, (-0.5, -44.1, -14.7))}

# ---- UNIST 코드에 없어 보수적으로 잡은 값. 실제 값을 받으면 바꿉니다. ----
# 갠트리 X, Y, Z가 갈 수 있는 [시작, 끝] (mm). X는 2026-12-29 실제 가공(O4001)에서 판의 112.5 mm 자리까지 갔고,
# 나머지는 UNIST 예시 G-code의 30 mm까지만 인정합니다. 공구가 시편에 박히지 않게 Z는 내리지 않습니다.
GANTRY_RANGE = ((-112.5, 30.0), (-30.0, 30.0), (0.0, 30.0))


class Specimen(RobotContract):
    """시편 윗면. 갠트리가 0일 때 왼쪽 위 모서리의 로봇 좌표와 크기입니다. 처음 값은 UNIST 판재이고, 모두 0일 때 공구가 그 모서리를 짚습니다."""

    x_mm: float = 768.9
    y_mm: float = -1.0
    z_mm: float = -502.247
    length_mm: float = Field(default=150.0, gt=0, le=1000)  # X 방향
    width_mm: float = Field(default=105.0, gt=0, le=1000)   # Y 방향
    thickness_mm: float = Field(default=10.0, gt=0, le=1000)
    # 고정용 구멍마다 [X, Y, 지름]. UNIST 판재를 찍은 사진에서 쟀습니다.
    holes: list[list[float]] = [[75.0, 10.0, 11.0], [75.0, 95.0, 11.0]]


class ReachReport(RobotContract):
    verdict: Literal["full", "partial", "none"]  # 전부 가능, 일부만 가능, 불가
    message: str
    coverage: float = 0.0                        # 네모에서 가공할 수 있는 부분의 비율(0~1)
    area_mm: list[float] | None = None           # 실제로 가공할 수 있는 네모
    gantry_mm: list[list[float]] | None = None   # 필요한 갠트리 X, Y, Z의 [시작, 끝]. 멈춰 있으면 두 값이 같습니다.
    joint_margin_deg: float | None = None        # 관절 한계까지 가장 적게 남는 각도
    blocked_by: str | None = None                # 더 넓게 못 하는 까닭(관절이나 갠트리 축)


def check_specimen(
    specimen: Specimen | None = None, area: Area | None = None, *, moved_by: Literal["arm", "gantry"] = "arm", tool: Tool = "mill",
    gantry: Point | None = None, depth_mm: float = 0.0, lift_mm: float = 0.0, margin_deg: float = 1.0, enough_mm: float = 20.0,
) -> ReachReport:
    """가공할 네모(비우면 윗면 전체)를 전부, 일부만, 또는 전혀 못 가공하는지 봅니다.

    로봇팔로 움직일 때 gantry를 비우면 갠트리를 어디에 세워 둘지도 찾습니다. 가공할 수 있는 네모의 짧은 변이 enough_mm보다 작으면 못 한다고 봅니다.
    """
    specimen = specimen or Specimen()
    area = area or (0.0, specimen.length_mm, 0.0, specimen.width_mm)
    if not (0 <= area[0] < area[1] <= specimen.length_mm and 0 <= area[2] < area[3] <= specimen.width_mm):
        return ReachReport(verdict="none", message=f"가공할 네모가 시편 밖으로 나갑니다. X 0~{specimen.length_mm:g}, Y 0~{specimen.width_mm:g} mm 안에서 정하세요.")
    heights = min(CUT_Z, -depth_mm), SAFE_Z + lift_mm
    if moved_by == "gantry":
        return _by_gantry(specimen, area, tool, heights, enough_mm)
    return _by_arm(specimen, area, tool, gantry, heights, margin_deg, enough_mm)


def side_margin(specimen: Specimen, y: float) -> float:
    """X와 Z는 갠트리가 맡고 로봇팔은 좌우로만 갈 때, 시편의 Y 자리에서 관절 한계까지 남는 각도"""
    return joint_margin(HOME[0], specimen.y_mm + y - TOOLS["mill"][1][1], HOME[2])[0]


def axis_area(specimen: Specimen, margin_deg: float = 1.0) -> Area | None:
    """X는 갠트리, Y는 로봇팔이 움직일 때 공구 끝이 갈 수 있는 네모(시편 좌표). UNIST가 실제로 깎은 방식입니다."""
    zero, (low, high) = _gantry_at(specimen, 0, 0, 0, "mill")[0], GANTRY_RANGE[0]
    sides = [y for y in range(-100, math.ceil(specimen.width_mm) + 101) if side_margin(specimen, y) >= margin_deg]
    return (round(zero - high, 1), round(zero - low, 1), min(sides), max(sides)) if sides else None


def reach_outline(specimen: Specimen, *, gantry: Point = (0.0, 0.0, 0.0), depth_mm: float = 0.0, lift_mm: float = 0.0, margin_deg: float = 1.0) -> list[list[float]]:
    """시편 윗면에서 로봇팔이 닿는 곳을 화면에 칠할 때 씁니다. Y마다 [Y, 닿기 시작하는 X, 끝나는 X]이고, 전혀 못 닿는 줄은 뺍니다."""
    heights, xs, rows = (min(CUT_Z, -depth_mm), SAFE_Z + lift_mm), [specimen.length_mm * i / 100 for i in range(101)], []
    for y in (specimen.width_mm * i / 20 for i in range(21)):
        reached = [x for x in xs if _margin(specimen, gantry, x, y, heights, "mill")[0] >= margin_deg]
        if reached:
            rows.append([round(y, 2), round(reached[0], 2), round(reached[-1], 2)])
    return rows


def _by_gantry(specimen: Specimen, area: Area, tool: Tool, heights: Heights, enough_mm: float) -> ReachReport:
    """M62: 로봇팔은 처음 자세로 멈춰 있고 갠트리가 네모를 훑습니다. 그래서 갠트리가 움직일 거리만 봅니다."""
    first, last = _gantry_at(specimen, area[1], area[2], heights[0], tool), _gantry_at(specimen, area[0], area[3], heights[1], tool)
    need = [[round(low, 1) + 0.0, round(high, 1) + 0.0] for low, high in zip(first, last)]
    text = "갠트리가 " + ", ".join(f"{name} {low:g}~{high:g}" for name, (low, high) in zip("XYZ", need)) + " mm로 움직여야 합니다."
    outside = _outside(need)
    if not outside:
        return ReachReport(verdict="full", coverage=1.0, area_mm=list(area), gantry_mm=need, message=f"{text} 전부 가공할 수 있습니다.")
    # 갠트리가 갈 수 있는 만큼만 남긴 네모입니다.
    zero, ((x_low, x_high), (y_low, y_high), _) = _gantry_at(specimen, 0, 0, 0, tool), GANTRY_RANGE
    box = max(area[0], zero[0] - x_high), min(area[1], zero[0] - x_low), max(area[2], y_low - zero[1]), min(area[3], y_high - zero[1])
    works = "Z" not in outside and _wide(box, enough_mm)
    text += f" 갠트리 {', '.join(outside)}축이 갈 수 있는 범위를 벗어나" + (f" {_place(box)}만 가공할 수 있습니다." if works else " 가공할 수 없습니다.")
    return ReachReport(
        verdict="partial" if works else "none", message=text, coverage=round(_size(box) / _size(area), 3) if works else 0.0, gantry_mm=need,
        area_mm=[round(edge, 1) + 0.0 for edge in box] if works else None, blocked_by=f"갠트리 {outside[0]}",
    )


def _by_arm(specimen: Specimen, area: Area, tool: Tool, gantry: Point | None, heights: Heights, margin_deg: float, enough_mm: float) -> ReachReport:
    """M 코드 없음: 갠트리를 한곳에 세워 두고 로봇팔이 네모를 훑습니다."""
    here = gantry or _best_gantry(specimen, area, tool, heights, margin_deg)
    parked = [[round(value, 1) + 0.0] * 2 for value in here]
    place = "갠트리를 " + (", ".join(f"{name} {value:g}" for name, (value, _) in zip("XYZ", parked)) + " mm에 세워 두면" if any(value for value, _ in parked) else "지금 자리에 두면")
    if outside := _outside(parked):
        return ReachReport(verdict="none", gantry_mm=parked, blocked_by=f"갠트리 {outside[0]}", message=f"{place} 갠트리 {', '.join(outside)}축이 갈 수 있는 범위를 벗어납니다.")
    xs, ys = _steps(area[0], area[1]), _steps(area[2], area[3])
    spots = [[_margin(specimen, here, x, y, heights, tool) for y in ys] for x in xs]
    good = [[margin >= margin_deg for margin, _ in column] for column in spots]
    coverage, box = sum(map(sum, good)) / (len(xs) * len(ys)), _largest_box(good, xs, ys)
    works = coverage == 1 or box is not None and _wide(box, enough_mm)
    blocked = Counter(name for column in spots for margin, name in column if margin < margin_deg).most_common(1)
    inside = [margin for x, column in zip(xs, spots) for y, (margin, _) in zip(ys, column) if box and box[0] <= x <= box[1] and box[2] <= y <= box[3]]
    if coverage == 1:
        text = f"{place} 로봇팔만으로 전부 가공할 수 있습니다(관절 여유 {min(inside):.1f}도)."
    else:
        text = f"{place} 로봇팔은 {coverage:.0%}에만 닿아({blocked[0][0]} 한계)" + (f" {_place(box)}만 가공할 수 있습니다." if works else " 가공할 수 없습니다.")
    return ReachReport(
        verdict="full" if coverage == 1 else "partial" if works else "none", message=text, coverage=round(coverage, 3), gantry_mm=parked,
        area_mm=[round(edge, 1) for edge in box] if works else None, joint_margin_deg=round(min(inside), 1) if works else None,
        blocked_by=blocked[0][0] if blocked else None,
    )


def arm_range(tool: Tool = "mill") -> dict[str, int]:
    """처음 자세에서 로봇팔만으로 한 방향씩 움직일 수 있는 거리(mm). 앞에서 로봇을 바라볼 때의 방향입니다."""
    ways = {"앞": (1, 0, 0), "뒤": (-1, 0, 0), "왼쪽": (0, -1, 0), "오른쪽": (0, 1, 0), "위": (0, 0, 1), "아래": (0, 0, -1)}

    def farthest(way: tuple[int, int, int]) -> int:
        far = 0
        while joint_margin(*(at + step * (far + 1) for at, step in zip(HOME, way)), TOOLS[tool][0])[0] >= 0:
            far += 1
        return far

    return {name: farthest(way) for name, way in ways.items()}


def _gantry_at(specimen: Specimen, x: float, y: float, z: float, tool: Tool) -> Point:
    """로봇팔이 처음 자세일 때 공구가 시편의 (x, y, z)에 닿는 갠트리 위치. 갠트리 X는 시편을, Y와 Z는 로봇팔을 옮깁니다."""
    touch = [a + b for a, b in zip(HOME, TOOLS[tool][1])]
    return touch[0] - specimen.x_mm - x, specimen.y_mm + y - touch[1], specimen.z_mm + z - touch[2]


def _best_gantry(specimen: Specimen, area: Area, tool: Tool, heights: Heights, margin_deg: float) -> Point:
    """지금 자리(0)에서 네모 가운데가 로봇팔 앞에 오는 자리까지 조금씩 옮겨 보고, 가장 많이 닿는 자리 중 가장 덜 옮긴 곳을 고릅니다."""
    middle = (area[0] + area[1]) / 2, (area[2] + area[3]) / 2
    goal = [min(max(value, low), high) for value, (low, high) in zip(_gantry_at(specimen, *middle, 0.0, tool), GANTRY_RANGE)]
    spots = [(x, y) for x in _steps(area[0], area[1]) for y in (area[2], middle[1], area[3])]
    places = [tuple(value * step / 10 for value in goal) for step in range(11)]
    return max(places, key=lambda place: sum(_margin(specimen, place, x, y, heights, tool)[0] >= margin_deg for x, y in spots))


def _outside(need: list[list[float]]) -> list[str]:
    """갈 수 있는 범위를 벗어나는 갠트리 축."""
    return [name for name, (low, high), (first, last) in zip("XYZ", need, GANTRY_RANGE) if low < first or high > last]


def _size(box: Area) -> float:
    return (box[1] - box[0]) * (box[3] - box[2])


def _wide(box: Area, enough_mm: float) -> bool:
    return min(box[1] - box[0], box[3] - box[2]) >= enough_mm


def _place(box: Area) -> str:
    return f"X {box[0]:g}~{box[1]:g}, Y {box[2]:g}~{box[3]:g} mm"


def _margin(specimen: Specimen, gantry: Point, x: float, y: float, heights: Heights, tool: Tool) -> tuple[float, str]:
    """시편의 그 자리에 닿을 때와 위로 비켜 있을 때 중, 관절 한계까지 적게 남는 쪽의 각도와 관절."""
    tilt, off = TOOLS[tool]
    front, side, level = specimen.x_mm + x + gantry[0] - off[0], specimen.y_mm + y - gantry[1] - off[1], specimen.z_mm - gantry[2] - off[2]
    return min(joint_margin(front, side, level + z, tilt) for z in heights)


def joint_margin(x: float, y: float, z: float, tilt: float = 0.0) -> tuple[float, str]:
    """공구 끝이 로봇 좌표의 그 점에 있을 때, 관절 한계까지 가장 적게 남은 각도와 그 관절. 한계를 넘거나 닿지 않으면 음수입니다."""
    angles = joint_angles(x, y, z, tilt)
    if angles is None:
        return -math.inf, "팔 길이"
    return min((min(angle - low, high - angle), name) for name, low, angle, high in zip(JOINTS, LOW, angles, HIGH))


def joint_angles(x: float, y: float, z: float, tilt: float = 0.0) -> list[float] | None:
    """공구를 tilt도 기울여 공구 끝을 그 점에 둘 때의 모터 각도 J1~J5(도). 팔이 짧아 닿지 않으면 None입니다.

    UNIST의 Test_FKIK.EvaluateRobotTarget과 5,000개가 넘는 자세에서 0.0001도 안으로 같았습니다(판재 위 2,800개 포함).
    """
    down_y, down_z = math.sin(math.radians(tilt)), -math.cos(math.radians(tilt))
    # 공구 길이만큼 먼저 빼 두면, 나머지는 손목에서 앞으로 뻗은 부분(TOOL_OUT)만 자세에 따라 바뀝니다.
    y, z = y - TOOL_DOWN * down_y, z - TOOL_DOWN * down_z

    def fore(j2: float, j3: float) -> tuple[float, float, float, float, float]:
        """아래팔 방향(앞, 왼쪽, 위)과 그것을 공구에 수직이 되게 눕힌 방향의 길이, 공구 방향 성분."""
        front, left, up = math.cos(j3) * math.cos(j2), math.sin(j3), math.cos(j3) * math.sin(j2)
        along = left * down_y + up * down_z
        return front, left, up, math.sqrt(1 - along * along), along

    j2 = j3 = 0.0
    for _ in range(200):
        before = j2, j3
        # 좌우는 J3, 앞뒤는 J1, 높이는 J2가 정합니다. 서로 조금씩 영향을 줘서 값이 멈출 때까지 되풀이합니다.
        _, left, _, flat, along = fore(j2, j3)
        side = (y - TOOL_OUT * (left - along * down_y) / flat) / FORE
        if abs(side) > 1:
            return None
        j3 = math.asin(side)
        front, _, up, flat, along = fore(j2, j3)
        swing = (BASE + ELBOW * math.cos(j2) + FORE * front + TOOL_OUT * front / flat - x) / UPPER
        if abs(swing) > 1:
            return None
        j1 = math.asin(swing)
        rise = (z + UPPER * math.cos(j1) - TOOL_OUT * (up - along * down_z) / flat) / (ELBOW + FORE * math.cos(j3))
        if abs(rise) > 1:
            return None
        j2 = math.asin(rise)
        if abs(j2 - before[0]) + abs(j3 - before[1]) < 1e-9:
            break
    else:
        return None
    _, left, up, flat, along = fore(j2, j3)
    # 손목의 두 각도는 공구 방향에서 바로 나옵니다.
    turn = math.cos(j3) * down_y - math.sin(j3) * math.sin(j2) * down_z, -math.cos(j2) * down_z
    return [math.degrees(angle) for angle in (j1, j2, j3, math.atan2(turn[0], turn[1]), math.asin(-along))]


def _steps(low: float, high: float) -> list[float]:
    """2.5 mm 간격으로 나눈 자리. 150 mm보다 크면 60칸으로 나눕니다."""
    count = min(60, max(4, math.ceil((high - low) / 2.5)))
    return [low + (high - low) * index / count for index in range(count + 1)]


def _largest_box(good: list[list[bool]], xs: list[float], ys: list[float]) -> Area | None:
    """모두 닿는 자리로만 이뤄진 가장 넓은 네모."""
    best, size = None, 0.0
    for first in range(len(xs)):
        rows = good[first]
        for last in range(first + 1, len(xs)):
            rows, start = [a and b for a, b in zip(rows, good[last])], None
            for index, ok in enumerate([*rows, False]):
                if ok and start is None:
                    start = index
                elif not ok and start is not None:
                    found = (xs[last] - xs[first]) * (ys[index - 1] - ys[start])
                    if found > size:
                        best, size = (xs[first], xs[last], ys[start], ys[index - 1]), found
                    start = None
    return best


def main() -> None:
    parser = argparse.ArgumentParser(description="시편을 UNIST 갠트리 로봇으로 가공할 수 있는지 계산합니다. 단위는 mm이고, 시편 왼쪽 위 모서리가 0입니다.")
    parser.add_argument("--position", type=float, nargs=3, metavar=("X", "Y", "Z"), help="갠트리 0일 때 왼쪽 위 모서리의 로봇 좌표(비우면 공구가 짚는 자리)")
    parser.add_argument("--size", type=float, nargs=2, metavar=("X", "Y"), default=[150.0, 105.0], help="시편 크기")
    parser.add_argument("--area", type=float, nargs=4, metavar=("X0", "X1", "Y0", "Y1"), help="가공할 네모(비우면 윗면 전체)")
    given = parser.parse_args()
    corner = dict(zip(("x_mm", "y_mm", "z_mm"), given.position or ()))
    specimen, area = Specimen(length_mm=given.size[0], width_mm=given.size[1], **corner), tuple(given.area) if given.area else None
    print("[로봇팔 가동범위] " + ", ".join(f"{name} {far}" for name, far in arm_range().items()) + " mm")
    for name, options in (("로봇팔만, 갠트리는 지금 자리", {"gantry": (0.0, 0.0, 0.0)}), ("로봇팔만, 갠트리를 옮겨 세움", {}), ("갠트리만(M62)", {"moved_by": "gantry"})):
        report = check_specimen(specimen, area, **options)
        print(f"[{name}] {report.verdict}: {report.message}")


if __name__ == "__main__":
    main()
