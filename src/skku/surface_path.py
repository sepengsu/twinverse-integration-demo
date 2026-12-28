"""평면을 왕복하는 공구 경로를 만듭니다. 계산만 하며 Twinverse MCP로 발행하지 않습니다.

연구실의 다른 경로 알고리즘을 쓰려면 결과를 CSV(x,y,z mm)로 저장하고 SKKU_PATH_FILE에 경로를 적습니다.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from skku.backend import PathGenerationError
from skku.gcode import cross_hatch, split
from skku.models import RobotContract
from skku.reach import check_specimen


Number = Annotated[float, Field(allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class SurfaceRegion(RobotContract):
    """작업 원점 기준 가공 영역(mm)."""

    x_min_mm: Number
    x_max_mm: Number
    y_min_mm: Number
    y_max_mm: Number

    @model_validator(mode="after")
    def check_order(self) -> "SurfaceRegion":
        if not (self.x_min_mm < self.x_max_mm and self.y_min_mm < self.y_max_mm):
            raise ValueError("가공 영역의 최솟값은 최댓값보다 작아야 합니다.")
        return self


class SurfacePathInput(RobotContract):
    goal: str = Field(default="", exclude_if=lambda value: not value)
    part_id: str = ""
    region: SurfaceRegion
    step_over_mm: Positive = 5.0
    # 원점 높이(0)에서 왕복하고, 이동할 때는 이 높이로 올라갑니다.
    approach_height_mm: Positive = 10.0
    feed_rate_mm_min: Positive
    spindle_speed_rpm: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0
    # UNIST Agent에게 넘길 G-code로 만듭니다. lift_mm는 시편에서 띄우는 높이이고 0이면 시편에 닿습니다.
    gcode: bool = False
    lift_mm: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 10.0


class SurfacePathRequest(RobotContract):
    schema_version: Literal["1.0"] = "1.0"
    request_id: str = Field(min_length=1)
    global_task_id: str = Field(min_length=1)
    capability: Literal["surface_path_planning"] = "surface_path_planning"
    input: SurfacePathInput
    execution_mode: Literal["plan_only"] = "plan_only"


class PathPoint(RobotContract):
    target_id: str
    role: Literal["approach", "pass_start", "pass_end", "retract", "return", "waypoint"]
    position: list[Number] = Field(min_length=3, max_length=3)


class SurfacePathArtifact(RobotContract):
    schema_version: Literal["1.0"] = "1.0"
    artifact_type: Literal["surface_path"] = "surface_path"
    request_id: str
    global_task_id: str
    plan_id: str
    path_id: str
    status: Literal["planned"] = "planned"
    execution_mode: Literal["plan_only"] = "plan_only"
    planner: str
    frame_id: Literal["work_origin"] = "work_origin"
    unit: Literal["mm"] = "mm"
    tool_direction: list[Number] = Field(default_factory=lambda: [0.0, 0.0, -1.0], min_length=3, max_length=3)
    feed_rate_mm_min: Positive
    spindle_speed_rpm: Number
    pass_count: int
    path_length_mm: Number
    estimated_seconds: Number
    targets: list[PathPoint] = Field(min_length=2)
    gcode: str = ""


class SurfacePathPlanner:
    def __init__(self, path_file: Path | None = None) -> None:
        self.path_file = path_file

    async def plan(self, request: SurfacePathRequest) -> SurfacePathArtifact:
        values, region, gcode = request.input, request.input.region, ""
        if values.gcode:
            if self.path_file is not None:
                raise PathGenerationError("G-code는 화면에 넣은 범위로 만듭니다. site.env의 SKKU_PATH_FILE 줄을 지우고 다시 켜세요.")
            # 갠트리는 지금 자리에 두고 로봇팔만 움직입니다. 시편 밖이거나 팔이 닿지 않으면 만들지 않습니다.
            report = check_specimen(area=(region.x_min_mm, region.x_max_mm, region.y_min_mm, region.y_max_mm), gantry=(0.0, 0.0, 0.0), lift_mm=values.lift_mm)
            if report.verdict != "full":
                raise PathGenerationError(report.message)
            gcode, points = cross_hatch((region.x_min_mm, region.x_max_mm), (region.y_min_mm, region.y_max_mm),
                                        values.step_over_mm, values.feed_rate_mm_min, values.lift_mm)
        else:
            points = self._from_file(self.path_file) if self.path_file is not None else _raster(values)
        positions = [point["position"] for point in points]
        length = sum(math.dist(a, b) for a, b in zip(positions, positions[1:]))
        return SurfacePathArtifact(
            request_id=request.request_id, global_task_id=request.global_task_id,
            plan_id=f"SP-{request.global_task_id}", path_id=f"PATH-{request.global_task_id}",
            planner="gcode" if gcode else f"file:{self.path_file.name}" if self.path_file is not None else "raster",
            feed_rate_mm_min=values.feed_rate_mm_min, spindle_speed_rpm=values.spindle_speed_rpm,
            pass_count=sum(point["role"] == "pass_end" for point in points),
            path_length_mm=round(length, 3), estimated_seconds=round(length / values.feed_rate_mm_min * 60, 2),
            targets=[PathPoint(target_id=f"P{index:03d}", **point) for index, point in enumerate(points, start=1)], gcode=gcode,
        )

    @staticmethod
    def _from_file(path: Path) -> list[dict[str, Any]]:
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = [row for row in csv.reader(stream) if row and any(cell.strip() for cell in row)]
            if rows and not _is_number(rows[0][0]):
                rows = rows[1:]  # 첫 줄이 열 이름이면 건너뜁니다.
            points = [[float(cell) for cell in row[:3]] for row in rows]
        except (OSError, ValueError) as exc:
            raise PathGenerationError(f"경로 파일을 읽지 못했습니다({path}): {exc}") from exc
        if len(points) < 2 or any(len(point) != 3 for point in points):
            raise PathGenerationError(f"경로 파일에는 x,y,z가 든 줄이 두 개 이상 필요합니다: {path}")
        return [{"role": "waypoint", "position": point} for point in points]


def _raster(values: SurfacePathInput) -> list[dict[str, Any]]:
    """첫 점 위로 접근 → X 방향 왕복 → 위로 빠짐 → 원점 위로 복귀."""
    region, height = values.region, values.approach_height_mm
    rows = split(region.y_min_mm, region.y_max_mm, values.step_over_mm)
    points = [{"role": "approach", "position": [region.x_min_mm, rows[0], height]}]
    for index, y in enumerate(rows):
        start, end = (region.x_min_mm, region.x_max_mm) if index % 2 == 0 else (region.x_max_mm, region.x_min_mm)
        points.append({"role": "pass_start", "position": [start, y, 0.0]})
        points.append({"role": "pass_end", "position": [end, y, 0.0]})
    x, y, _ = points[-1]["position"]
    points.append({"role": "retract", "position": [x, y, height]})
    points.append({"role": "return", "position": [0.0, 0.0, height]})
    return points


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True
