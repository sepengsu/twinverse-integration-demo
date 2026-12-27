"""UNIST 작업 정책. 모든 좌표 변환, 검사 순서, 승인, 진행 판단은 Python에서 수행합니다."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from agent_shared.config import UnistSiteConfig
from unist.bridge import MAX_TRACE, UnityJob
from unist.contracts import TaskExecutionRequest, VERTICAL_TOOL, _inside
from unist.tcp_protocol import ProtocolError

CHECK_STEP_MM = 2.0
REACH_MM = 0.5
GANTRY_MM = 0.02
JOINT_DEG = 0.005
STALL_SECONDS = 3.0
POLL_SECONDS = 0.04
Vector = list[float]


class Pose(BaseModel):
    model_config = ConfigDict(strict=True)
    tcp: list[FiniteFloat] = Field(min_length=3, max_length=3)
    gantry: list[FiniteFloat] = Field(min_length=3, max_length=3)
    motors: list[FiniteFloat] = Field(min_length=5, max_length=5)
    pending: int = Field(ge=0)
    paused: bool
    truncated: bool
    rpm: FiniteFloat
    fixed_dt: FiniteFloat = Field(gt=0)


class Robot(Protocol):
    origin: Pose | None

    async def call(self, op: str, **parameters: Any) -> dict[str, Any]: ...


class Halt(Exception):
    """에이전트가 현재 작업을 더 진행할 수 없는 이유."""


def _sub(a: Vector, b: Vector) -> Vector:
    return [x - y for x, y in zip(a, b)]


def _lerp(a: Vector, b: Vector, t: float) -> Vector:
    return [x + (y - x) * t for x, y in zip(a, b)]


def _deviation(point: Vector, start: Vector, end: Vector) -> float:
    length = math.dist(start, end)
    if not length:
        return math.dist(point, end)
    t = sum(a * b for a, b in zip(_sub(point, start), _sub(end, start))) / length**2
    return math.dist(point, _lerp(start, end, min(1.0, max(0.0, t))))


def absolute_path(request: TaskExecutionRequest, origin: Vector, current: Vector) -> list[Vector]:
    """고정 원점 기준 좌표를 변환합니다. 첫 점과 현재 위치 중 더 높은 쪽에서 수평 이동합니다."""
    points = [current]
    here, first = _sub(current, origin), request.targets[0].position
    height = max(here[2], first[2])
    for local in [[here[0], here[1], height], [first[0], first[1], height], *(point.position for point in request.targets)]:
        point = [a + b for a, b in zip(origin, local)]
        if math.dist(points[-1], point) > .001:
            points.append(point)
    if len(points) < 2:
        raise Halt("서로 다른 경로점이 없습니다.")
    return points


def _same_origin(pose: Pose, start: Pose) -> None:
    if pose.pending or pose.paused or abs(pose.rpm) > .01:
        raise Halt("작업 시작 전 이동 대기열과 일시정지, 스핀들 상태를 확인하세요.")
    if (math.dist(start.tcp, pose.tcp) > .02 or math.dist(start.gantry, pose.gantry) > GANTRY_MM
            or any(abs(a - b) > JOINT_DEG for a, b in zip(start.motors, pose.motors))):
        raise Halt("검사한 로봇 자세 또는 작업 원점이 바뀌었습니다. 새 작업을 요청하세요.")


class Controller:
    """단일 T3 작업의 수명 동안만 존재합니다. 전송 오류가 난 명령은 재시도하지 않습니다."""

    def __init__(self, robot: Robot, job: UnityJob, site: UnistSiteConfig, single_peer: Callable[[], bool]):
        self.robot, self.job = robot, job
        self.site, self.single_peer = site, single_peer
        self.request = job.request
        self.decision = ""
        self.started = 0.0
        self.owns_motion = False
        self.last_trace = -math.inf
        self.distance = 0.0

    def checkpoint(self) -> None:
        if self.job.stop_reason or self.job.ended:
            raise Halt(self.job.stop_reason or self.job.message)
        if not self.single_peer():
            raise Halt("Unity가 둘 이상 연결되어 작업을 중단했습니다.")

    async def call(self, op: str, **args: Any) -> dict[str, Any]:
        self.checkpoint()
        result = await self.robot.call(op, **args)
        self.checkpoint()
        if result.get("ok") is not True:
            raise Halt(str(result.get("error") or f"Unity 함수 호출 실패 ({op})")[:300])
        return result

    async def pose(self) -> Pose:
        return Pose.model_validate(await self.call("state"))

    async def check(self, start: Pose, path: list[Vector]) -> None:
        _same_origin(start, start)
        self.job.values.update(origin_tcp_mm=self.origin.tcp, gantry_mm=self.origin.gantry)
        margin = math.inf
        for index, point in enumerate(path):
            before = path[max(0, index - 1)]
            length = math.dist(before, point)
            # Test_FKIK는 FixedUpdate 한 번당 점 하나를 미리 할당합니다.
            if length * 60 / self.request.feed_rate_mm_min / start.fixed_dt > 20000:
                raise Halt("구간당 보간점이 20,000개를 넘습니다. 경로를 분할하거나 이송속도를 확인하세요.")
            count = max(1, math.ceil(length / CHECK_STEP_MM))
            for k in range(1, count + 1):
                sample = _lerp(before, point, k / count)
                answer = await self.call("evaluate", target=sample, direction=VERTICAL_TOOL)
                if answer.get("reachable") is not True:
                    raise Halt(f"도달할 수 없는 작업 좌표(mm) {tuple(round(x, 3) for x in _sub(sample, self.origin.tcp))}")
                value = answer.get("margin")
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ProtocolError("도달 검사에 관절 여유값이 없습니다.")
                margin = min(margin, value)
                if index == 0:
                    motors = answer.get("solution")
                    if not isinstance(motors, list) or len(motors) != 5 or any(
                        type(b) not in (float, int) or not math.isfinite(b) or abs(a - b) > .1
                        for a, b in zip(start.motors, motors)
                    ):
                        raise Halt("작업 원점에서 공구를 수직 아래로 맞춰 주세요.")
        self.job.values["min_joint_margin_deg"] = round(margin, 4)
        _same_origin(await self.pose(), start)
        self.job.tcp_command = {"op": "evaluate", "margin_deg": round(margin, 4)}

    async def wait_for_operator(self, start: Pose) -> None:
        self.job.move_to("waiting_approval", "UNIST PC의 외부 에이전트에서 작업 원점과 경로를 확인하고 승인하세요.")
        end = time.monotonic() + self.site.approval_timeout_seconds
        while not self.decision:
            if time.monotonic() >= end:
                raise Halt("작업자 승인 시간을 초과했습니다.")
            _same_origin(await self.pose(), start)
            await asyncio.sleep(.1)
        self.checkpoint()
        if self.decision != "approve":
            raise Halt("UNIST 작업자가 거절했습니다.")
        if time.monotonic() >= end:
            raise Halt("작업자 승인 시간을 초과했습니다.")
        _same_origin(await self.pose(), start)
        self.robot.origin = self.origin
        self.job.approved = True
        self.job.move_to("approved")

    def record(self, pose: Pose, origin: Vector, start: Vector, end: Vector, total: float) -> None:
        elapsed = time.monotonic() - self.started
        error = _deviation(pose.tcp, start, end)
        moved = self.distance + min(math.dist(start, end), math.dist(start, pose.tcp))
        self.job.progress = min(.999, max(self.job.progress, moved / total))
        self.job.values.update(
            travelled_mm=round(moved, 4), executed_seconds=round(elapsed, 4),
            max_deviation_mm=round(max(error, self.job.values.get("max_deviation_mm", 0)), 4),
        )
        if not pose.pending or elapsed - self.last_trace >= max(.1, self.request.estimated_seconds() / 450):
            row = [round(v, 4) for v in (elapsed, *_sub(pose.tcp, origin))]
            if len(self.job.trace) < MAX_TRACE:
                self.job.trace.append(row)
            self.last_trace = elapsed
        self.job.changed.set()
        if error > REACH_MM:
            raise Halt("트윈이 요청한 선분에서 벗어났습니다.")

    async def run_path(self, start: Pose, path: list[Vector]) -> None:
        total = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
        self.started = time.monotonic()
        self.job.trace.append([0.0, *[round(v, 4) for v in _sub(start.tcp, self.origin.tcp)]])
        rpm = self.request.spindle_speed_rpm
        if rpm:
            self.owns_motion = True
            spindle = Pose.model_validate(await self.call("spindle", rpm=rpm))
            if abs(spindle.rpm - rpm) > .01:
                raise Halt("스핀들 회전수가 요청과 다릅니다.")
            self.job.values["spindle_commanded_rpm"] = spindle.rpm
        self.job.tcp_command = {"op": "spindle", "rpm": spindle.rpm} if rpm else {}
        self.job.move_to("running")
        for segment, (a, b) in enumerate(zip(path, path[1:]), 1):
            now = await self.pose()
            if now.pending or now.paused or math.dist(now.tcp, a) > REACH_MM or math.dist(now.gantry, start.gantry) > GANTRY_MM:
                raise Halt("다음 이동 전에 트윈의 위치나 대기열이 바뀌었습니다.")
            if abs(now.rpm - rpm) > .01:
                raise Halt("스핀들 상태가 바뀌었습니다.")
            await self.call("dry_run", delta=_sub(b, now.tcp), samples=24)
            self.owns_motion = True
            reply = await self.call("move", target=b, direction=VERTICAL_TOOL, gantry=start.gantry,
                                    feed=self.request.feed_rate_mm_min)
            pose = Pose.model_validate(reply)
            self.job.moved = True
            # 진입 구간을 포함하므로 요청의 경로점 번호와 구분합니다. 성공 응답 뒤에만 보고합니다.
            self.job.tcp_command = {
                "op": "move", "segment": segment, "segments": len(path) - 1,
                "target_mm": [round(x, 4) for x in _sub(b, self.origin.tcp)],
                "feed_mm_min": self.request.feed_rate_mm_min,
            }
            previous, changed_at = pose.pending, time.monotonic()
            while True:
                if (pose.truncated or pose.paused or pose.pending > previous or abs(pose.rpm - rpm) > .01
                        or math.dist(pose.gantry, start.gantry) > GANTRY_MM):
                    raise Halt("경로 잘림, 외부 조작 또는 일시정지를 감지했습니다.")
                self.record(pose, self.origin.tcp, a, b, total)
                if not pose.pending:
                    break
                if pose.pending < previous:
                    changed_at = time.monotonic()
                if time.monotonic() - changed_at > STALL_SECONDS:
                    raise Halt("Unity 이동 대기열이 줄어들지 않습니다.")
                previous = pose.pending
                await asyncio.sleep(POLL_SECONDS)
                pose = await self.pose()
            error = math.dist(pose.tcp, b)
            self.job.values["final_error_mm"] = round(error, 4)
            if error > REACH_MM:
                raise Halt("경로점에 도달하기 전에 이동이 끝났습니다.")
            self.distance += math.dist(a, b)

    async def run(self) -> None:
        self.job.move_to("checking", "외부 에이전트가 Unity의 도달 검사 함수를 호출하고 있습니다.")
        try:
            start = await self.pose()
            self.origin = self.robot.origin or start
            if (math.dist(self.origin.gantry, start.gantry) > GANTRY_MM or
                    not _inside(_sub(start.tcp, self.origin.tcp), self.site.limits)):
                raise Halt("갠트리 또는 작업 위치가 원점 범위를 벗어났습니다. UNIST 콘솔에서 원점을 다시 지정하세요.")
            path = absolute_path(self.request, self.origin.tcp, start.tcp)
            await self.check(start, path)
            await self.wait_for_operator(start)
            await self.run_path(start, path)
            name = "TCP 모의 실행기" if self.job.executor == "fake_unity" else "Unity 트윈"
            phase, message = "completed", f"{name}에서 경로를 완료했습니다."
        except Halt as exc:
            phase = "stopped" if self.job.stop_reason else "rejected" if self.decision == "reject" else "failed"
            message = str(exc)
        finally:
            if self.owns_motion:
                # 취소가 들어와도 정지 명령은 보냅니다. 전송 실패 시 같은 명령을 재전송하지 않습니다.
                self.job.values["stop_confirmed"] = False
                reply = await self.robot.call("stop")
                final = Pose.model_validate(reply)
                confirmed = reply.get("ok") is True and final.pending == 0 and abs(final.rpm) <= .01
                self.job.values.update(stop_confirmed=confirmed, pending_after_stop=final.pending, rpm_after_stop=final.rpm)
                if not confirmed:
                    phase, message = "failed", "정지 미확인. UNIST에서 대기점과 스핀들 상태를 확인하세요."
        if not self.job.ended:
            if self.job.stop_reason:
                phase, message = "stopped", self.job.stop_reason
                if self.job.values.get("stop_confirmed") is False:
                    message += " 정지 미확인. 현장에서 확인하세요."
            if phase == "completed":
                self.job.progress = 1.0
            self.job.move_to(phase, message)
