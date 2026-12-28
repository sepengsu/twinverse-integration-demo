"""UNIST Agent에게 넘길 G-code를 만듭니다. 형식은 UNIST가 준 예시(9003_gcodetemplate.nc)와 같습니다.

가로 줄로 한 번, 세로 줄로 한 번 훑습니다. Z0을 시편 윗면으로 보고, lift만큼 전체를 띄울 수 있습니다.
스핀들은 G-code로 켤 수 없어 사람이 실행 전에 켜고 끝난 뒤 끕니다.
"""

from __future__ import annotations

import math
from typing import Any


# UNIST 예시의 값입니다. 옮겨 갈 때, 시편 바로 위, 시편에 닿을 때의 높이(mm)
SAFE_Z, NEAR_Z, CUT_Z = 5.0, 0.5, -0.015
# 높이를 바꿀 때와 시편에 닿을 때의 속도(mm/min)
Z_FEED, PLUNGE_FEED = 300.0, 60.0


def split(low: float, high: float, gap: float) -> list[float]:
    """low부터 high까지의 줄 위치. 딱 나누어떨어지지 않으면 요청한 간격보다 좁게 맞춥니다."""
    count = max(1, math.ceil((high - low) / gap - 1e-9))
    return [round(low + (high - low) * index / count, 4) for index in range(count + 1)]


def cross_hatch(
    x: tuple[float, float], y: tuple[float, float], gap: float, feed: float, lift: float, *, gantry: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """G-code와, 그 G-code가 지나가는 점을 함께 돌려줍니다. 세로 줄 간격은 예시처럼 가로 줄의 두 배입니다.

    gantry가 참이면 UNIST 예시처럼 M62를 넣어 갠트리로 움직이고, 아니면 로봇팔만 움직입니다.
    """
    text, points, at = ["%", "G21 G90 G94 G17", *(["M62"] if gantry else [])], [], {}

    def go(speed: float | None = None, role: str = "waypoint", **axes: float) -> None:
        at.update(axes)
        points.append({"role": role, "position": [round(at[name], 4) for name in "xyz"]})
        words = [f"{name.upper()}{word(value)}" for name, value in axes.items()]
        text.append(" ".join(["G01", *words, *([f"F{word(speed)}"] if speed else [])]))

    text.append("(가로 줄 래스터)")
    go(feed, x=x[0], y=y[0], z=SAFE_Z + lift)
    go(Z_FEED, z=NEAR_Z + lift)
    go(PLUNGE_FEED, z=CUT_Z + lift)
    for index, row in enumerate(split(*y, gap)):
        if index:
            go(y=row)
        go(feed, "pass_end", x=x[1 - index % 2], y=row)
    go(Z_FEED, z=NEAR_Z + lift)

    text.append("(세로 줄 교차)")
    go(feed, x=x[0], y=y[1], z=NEAR_Z + lift)
    go(PLUNGE_FEED, z=CUT_Z + lift)
    for index, column in enumerate(split(*x, gap * 2)):
        if index:
            go(x=column)
        go(feed, "pass_end", x=column, y=y[index % 2])
    go(Z_FEED, z=NEAR_Z + lift)
    go(Z_FEED, z=SAFE_Z + lift)
    return "\n".join([*text, *(["M63"] if gantry else []), "M30", "%"]), points


def word(value: float) -> str:
    """예시처럼 30은 30., 0.5는 0.5로 씁니다."""
    return f"{round(value, 4) + 0.0:.4f}".rstrip("0")
