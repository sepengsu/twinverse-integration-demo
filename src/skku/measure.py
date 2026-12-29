"""다 만든 G-code 글자만 다시 읽어, 시편이 실제로 어떻게 깎이는지 잽니다.

만들 때 쓴 계산을 쓰지 않습니다. 그래서 잘못 만든 G-code는 여기서 지시와 다른 값으로 드러납니다.
"""

from __future__ import annotations

import math
import re

from skku.reach import Point, Specimen


Spot = tuple[float, float]
Line = tuple[Spot, Spot]


def read_moves(text: str) -> tuple[list[tuple[Point, Point]], list[str]]:
    """G01 줄마다 [출발점, 도착점]과, 움직이는 쪽(갠트리, 로봇팔)이 잘못된 곳. 적지 않은 축은 앞의 값을 이어 씁니다."""
    at, moves, mover, wrong = [0.0, 0.0, 0.0], [], "", []
    for line in text.splitlines():
        line = re.sub(r"\(.*?\)", "", line).strip()
        if code := re.fullmatch(r"M6([0-3])", line):
            mover = {"0": "로봇팔", "2": "갠트리"}.get(code.group(1), "")
        if not re.match(r"G0?[01]\b", line):
            continue
        before = tuple(at)
        for name, value in re.findall(r"([XYZ])(-?\d+(?:\.\d*)?)", line):
            at["XYZ".index(name)] = float(value)
        for axis, name, right in ((0, "X", "갠트리"), (1, "Y", "로봇팔")):
            if moves and at[axis] != before[axis] and mover != right:
                wrong.append(f"{name}축은 {right} 담당, G-code는 {mover or '지정 없음'}")
        moves.append((before, tuple(at)))
    return moves, wrong


def measure(text: str, tool_diameter: float, specimen: Specimen) -> tuple[list[dict[str, float]], list[str]]:
    """깎인 홈마다 위치와 깊이를, 그리고 위험하거나 이상한 움직임을 돌려줍니다."""
    radius, (moves, problems) = tool_diameter / 2, read_moves(text)
    cuts: dict[Line, float] = {}  # 같은 자리를 여러 번 지나면 가장 깊은 것만 남깁니다.
    for (x0, y0, z0), (x1, y1, z1) in moves:
        over, low, sideways = _over_plate(((x0, y0), (x1, y1)), radius, specimen), min(z0, z1), (x0, y0) != (x1, y1)
        if over is None:
            continue  # 판 밖에서 움직입니다.
        if sideways and z0 != z1 and low < 0:
            problems.append(f"X {x1:g}, Y {y1:g}로 가면서 비스듬히 파고듭니다")
        if sideways and 0 <= low < 1:
            problems.append(f"X {x1:g}, Y {y1:g}로 갈 때 시편에 너무 붙어 움직입니다")
        if low < 0:
            line = min(over, over[::-1])
            cuts[line] = min(cuts.get(line, 0.0), low)

    # 공구가 지나간 자리가 겹치는 이동끼리 한 홈으로 묶습니다.
    groups: list[dict[Line, float]] = []
    for line, low in cuts.items():
        touching = [group for group in groups if any(_gap(line, other) < tool_diameter for other in group)]
        groups = [group for group in groups if group not in touching] + [{line: low, **{key: value for group in touching for key, value in group.items()}}]

    slots = []
    for group in groups:
        xs, ys = [x for line in group for x, _ in line], [y for line in group for _, y in line]
        depths = [-low for (start, end), low in group.items() if start != end] or [-low for low in group.values()]
        slot = {"x_from": max(0.0, min(xs) - radius), "x_to": min(specimen.length_mm, max(xs) + radius),
                "y_from": max(0.0, min(ys) - radius), "y_to": min(specimen.width_mm, max(ys) + radius), "depth": max(depths)}
        if specimen.holes:
            slot["hole_gap"] = min(hole_gap((*start, *end), tool_diameter, hole) for start, end in group for hole in specimen.holes)
        slots.append({key: round(value, 2) for key, value in slot.items()})
        if max(depths) - min(depths) > 0.01:
            problems.append(f"한 홈 안에서 깊이가 {min(depths):g}~{max(depths):g} mm로 고르지 않습니다")
        if max(depths) >= specimen.thickness_mm:
            problems.append("시편을 뚫고 지나갑니다")
    return sorted(slots, key=lambda slot: (slot["x_from"], slot["y_from"])), list(dict.fromkeys(problems))


def hole_gap(line: tuple[float, float, float, float], width: float, hole: list[float]) -> float:
    """폭이 width인 홈의 가장자리와 구멍 가장자리 사이의 거리"""
    return _from_line((hole[0], hole[1]), (line[:2], line[2:])) - hole[2] / 2 - width / 2


def _over_plate(line: Line, radius: float, specimen: Specimen) -> Line | None:
    """움직이는 길 중 공구가 판에 걸치는 부분. 걸치지 않으면 None입니다."""
    (x0, y0), (x1, y1) = line
    first, last = 0.0, 1.0
    for start, way, size in ((x0, x1 - x0, specimen.length_mm), (y0, y1 - y0, specimen.width_mm)):
        low, high = -radius - start, size + radius - start
        if way == 0:
            if not low < 0 < high:
                return None
            continue
        near, far = sorted((low / way, high / way))
        first, last = max(first, near), min(last, far)
    if first >= last and line[0] != line[1]:
        return None
    return tuple((round(x0 + (x1 - x0) * share, 4), round(y0 + (y1 - y0) * share, 4)) for share in (first, last))


def _gap(a: Line, b: Line) -> float:
    """두 선분 사이의 가장 가까운 거리"""
    if _cross(a, b):
        return 0.0
    return min(_from_line(a[0], b), _from_line(a[1], b), _from_line(b[0], a), _from_line(b[1], a))


def _from_line(point: Spot, line: Line) -> float:
    (ax, ay), (bx, by) = line
    long = (bx - ax) ** 2 + (by - ay) ** 2
    share = max(0.0, min(1.0, ((point[0] - ax) * (bx - ax) + (point[1] - ay) * (by - ay)) / long)) if long else 0.0
    return math.dist(point, (ax + share * (bx - ax), ay + share * (by - ay)))


def _cross(a: Line, b: Line) -> bool:
    def side(line: Line, point: Spot) -> float:
        return (line[1][0] - line[0][0]) * (point[1] - line[0][1]) - (line[1][1] - line[0][1]) * (point[0] - line[0][0])

    return side(a, b[0]) * side(a, b[1]) < 0 and side(b, a[0]) * side(b, a[1]) < 0
