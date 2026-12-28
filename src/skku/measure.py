"""다 만든 G-code 글자만 다시 읽어, 시편이 실제로 어떻게 깎이는지 잽니다.

만들 때 쓴 계산을 쓰지 않습니다. 그래서 잘못 만든 G-code는 여기서 지시와 다른 값으로 드러납니다.
"""

from __future__ import annotations

import math
import re

from skku.reach import Point, Specimen


Spot = tuple[float, float]
Line = tuple[Spot, Spot]


def read_moves(text: str) -> list[tuple[Point, Point]]:
    """G01 줄마다 [출발점, 도착점]. 적지 않은 축은 앞의 값을 이어 쓰고, 처음 자리는 시편 모서리(0, 0, 0)입니다."""
    at, moves = [0.0, 0.0, 0.0], []
    for line in text.splitlines():
        if re.match(r"G0?[01]\b", line):
            before = tuple(at)
            for name, value in re.findall(r"([XYZ])(-?\d+(?:\.\d*)?)", line):
                at["XYZ".index(name)] = float(value)
            moves.append((before, tuple(at)))
    return moves


def measure(text: str, tool_diameter: float, specimen: Specimen) -> tuple[list[dict[str, float]], list[str]]:
    """깎인 홈마다 위치와 깊이를, 그리고 위험하거나 이상한 움직임을 돌려줍니다."""
    cuts: dict[Line, float] = {}  # 같은 자리를 여러 번 지나면 가장 깊은 것만 남깁니다.
    problems: list[str] = []
    for (x0, y0, z0), (x1, y1, z1) in read_moves(text):
        low, sideways = min(z0, z1), (x0, y0) != (x1, y1)
        if sideways and z0 != z1 and low < 0:
            problems.append(f"X {x1:g}, Y {y1:g}로 가면서 비스듬히 파고듭니다")
        if sideways and 0 <= low < 1:
            problems.append(f"X {x1:g}, Y {y1:g}로 갈 때 시편에 너무 붙어 움직입니다")
        if low < 0:
            line = min(((x0, y0), (x1, y1)), ((x1, y1), (x0, y0)))
            cuts[line] = min(cuts.get(line, 0.0), low)

    # 공구가 지나간 자리가 겹치는 이동끼리 한 홈으로 묶습니다.
    groups: list[dict[Line, float]] = []
    for line, low in cuts.items():
        touching = [group for group in groups if any(_gap(line, other) < tool_diameter for other in group)]
        groups = [group for group in groups if group not in touching] + [{line: low, **{key: value for group in touching for key, value in group.items()}}]

    radius, slots = tool_diameter / 2, []
    for group in groups:
        xs, ys = [x for line in group for x, _ in line], [y for line in group for _, y in line]
        depths = [-low for (start, end), low in group.items() if start != end] or [-low for low in group.values()]
        slot = {"x_from": min(xs) - radius, "x_to": max(xs) + radius, "y_from": min(ys) - radius, "y_to": max(ys) + radius, "depth": max(depths)}
        slots.append({key: round(value, 2) for key, value in slot.items()})
        if max(depths) - min(depths) > 0.01:
            problems.append(f"한 홈 안에서 깊이가 {min(depths):g}~{max(depths):g} mm로 고르지 않습니다")
        if slot["x_from"] < 0 or slot["y_from"] < 0 or slot["x_to"] > specimen.length_mm or slot["y_to"] > specimen.width_mm:
            problems.append("시편 밖으로 나가 깎습니다")
        if max(depths) >= specimen.thickness_mm:
            problems.append("시편을 뚫고 지나갑니다")
    return sorted(slots, key=lambda slot: (slot["x_from"], slot["y_from"])), list(dict.fromkeys(problems))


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
