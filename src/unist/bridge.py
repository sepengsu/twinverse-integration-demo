"""같은 PC의 Unity와 실행 작업 하나를 주고받습니다.

Unity 스크립트(A2AUnistBridge)가 주기적으로 물어보고(`/bridge/job`) 상태를 알려 옵니다(`/bridge/report`).
Unity가 먼저 연결하므로 Unity 쪽에 서버나 외부 라이브러리가 필요 없습니다.
"""

from __future__ import annotations

import asyncio
import math
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from agent_shared.config import UnistSiteConfig
from unist.contracts import TaskExecutionRequest


# 앞으로만 갑니다. 승인하지 않은 작업은 running으로 갈 수 없습니다.
PHASES = ("queued", "checking", "waiting_approval", "approved", "running")
END_PHASES = ("completed", "rejected", "stopped", "failed")
PHASE_TEXT = {
    "queued": "Unity에 전달했습니다.",
    "checking": "Unity가 경로에 도달할 수 있는지 검사하고 있습니다.",
    "waiting_approval": "UNIST 작업자의 승인을 기다립니다.",
    "approved": "UNIST 작업자가 승인했습니다.",
    "running": "경로를 실행하고 있습니다.",
}
CONNECTED_SECONDS = 5.0
LOST_JOB_SECONDS = 2.0
MAX_TRACE = 1000


class BridgeError(ValueError):
    """Unity 보고가 순서나 형식에 맞지 않을 때."""


@dataclass
class UnityJob:
    request: TaskExecutionRequest
    report_key: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    phase: str = "queued"
    message: str = PHASE_TEXT["queued"]
    progress: float = 0.0
    executor: str = "none"
    approved: bool = False
    moved: bool = False
    machine_connected: bool = False
    stop_reason: str = ""
    dropped_at: float = 0.0
    # 작업을 받을 Unity. 다른 Unity가 물어봐도 주지 않습니다.
    instance: str = ""
    timestamps: dict[str, str] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    trace: list[list[float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    # 진행 보고용으로만 보존합니다. 실행 결과나 다음 지령의 입력으로 쓰지 않습니다.
    tcp_command: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.timestamps.setdefault("queued", _now())

    @property
    def ended(self) -> bool:
        return self.phase in END_PHASES

    def move_to(self, phase: str, message: str = "") -> None:
        self.phase = phase
        self.message = message or PHASE_TEXT.get(phase, self.message)
        self.timestamps.setdefault(phase, _now())
        self.changed.set()


class UnityBridge:
    def __init__(self, site: UnistSiteConfig) -> None:
        self.site = site
        self.job: UnityJob | None = None
        self._seen: dict[str, float] = {}
        self.scene = ""
        self.executor = "none"
        self.unity_phase = ""

    @property
    def instances(self) -> list[str]:
        """지금 물어보고 있는 Unity들. 둘 이상이면 어느 쪽이 움직일지 알 수 없습니다."""
        now = time.monotonic()
        return [key for key, at in self._seen.items() if now - at < CONNECTED_SECONDS]

    @property
    def connected(self) -> bool:
        return bool(self.instances)

    @property
    def active_job(self) -> UnityJob | None:
        return self.job if self.job is not None and not self.job.ended else None

    def silent_seconds(self, job: UnityJob) -> float:
        seen_at = self._seen.get(job.instance)
        return time.monotonic() - seen_at if seen_at is not None else math.inf

    def health(self) -> dict[str, Any]:
        job = self.active_job
        return {
            "connected": self.connected, "instances": len(self.instances), "executor": self.executor,
            "scene": self.scene, "phase": self.unity_phase,
            "job": {"request_id": job.request.request_id, "phase": job.phase, "progress": round(job.progress, 3)} if job else None,
        }

    def offer(self, job: UnityJob) -> None:
        if self.active_job is not None:
            raise BridgeError(f"다른 작업이 진행 중입니다: {self.active_job.request.request_id}")
        job.instance = self.instances[0]
        self.job = job

    def poll(self, query: dict[str, str]) -> dict[str, Any]:
        """Unity가 0.3초쯤마다 부릅니다. Unity의 JsonUtility에 맞춰 null 대신 빈 값을 씁니다."""
        instance = query.get("instance", "")[:64]
        self._seen = {key: at for key, at in self._seen.items() if time.monotonic() - at < 60} | {instance: time.monotonic()}
        self.scene = query.get("scene", "")[:100]
        self.executor = "fake_unity" if query.get("executor") == "fake_unity" else "unity"
        self.unity_phase = query.get("phase", "")[:40]
        holding = query.get("request_id", "")
        job = self.active_job
        reply: dict[str, Any] = {"stop": False, "stop_reason": "", "has_job": False}
        if job is None or (holding and holding != job.request.request_id):
            # 이미 끝났거나 이 서버가 모르는 작업을 Unity가 붙들고 있으면 멈추게 합니다.
            if holding:
                reply.update(stop=True, stop_reason="어댑터가 더는 기다리지 않는 작업입니다.")
            return reply
        if instance != job.instance:
            return reply
        if job.stop_reason:
            reply.update(stop=bool(holding), stop_reason=job.stop_reason)
            if not holding:
                # Unity가 받기 전에 취소됐으므로 움직인 적이 없습니다.
                job.move_to("stopped", job.stop_reason)
            return reply
        if holding:
            job.dropped_at = 0.0
        elif job.phase == "queued":
            reply.update(has_job=True, job=self._job_json(job))
        elif not job.dropped_at:
            job.dropped_at = time.monotonic()
        elif time.monotonic() - job.dropped_at > LOST_JOB_SECONDS:
            # Play를 껐다 켜면 Unity는 받아 둔 작업을 잊습니다. 같은 작업을 다시 주지 않습니다.
            job.move_to("failed", "Unity가 다시 시작돼 진행하던 작업을 잃었습니다. 새 요청으로 다시 시작하세요.")
        return reply

    def _job_json(self, job: UnityJob) -> dict[str, Any]:
        request, limits = job.request, self.site.limits
        machine = request.execution_mode == "machine_dry_run"
        return {
            "request_id": request.request_id, "global_task_id": request.global_task_id, "report_key": job.report_key,
            "execution_mode": request.execution_mode, "path_id": request.path_id,
            "feed_rate_mm_min": request.feed_rate_mm_min, "spindle_speed_rpm": request.spindle_speed_rpm,
            # 실제 장비에서는 따로 허용하지 않는 한 스핀들을 돌리지 않습니다.
            "spindle_command_rpm": request.spindle_speed_rpm if not machine or self.site.spindle_on_machine else 0.0,
            "tool_direction": request.tool_direction,
            "path_length_mm": request.path_length_mm(), "estimated_seconds": request.estimated_seconds(),
            "max_feed_mm_min": limits.max_feed_mm_min, "max_spindle_rpm": limits.max_spindle_rpm,
            "min_position": [limits.x_min_mm, limits.y_min_mm, limits.z_min_mm],
            "max_position": [limits.x_max_mm, limits.y_max_mm, limits.z_max_mm],
            "notes": "\n".join(request.notes),
            "targets": [target.model_dump(mode="json") for target in request.targets],
        }

    def report(self, data: Any) -> dict[str, Any]:
        """Unity가 보낸 단계·진행률·결과를 기록합니다. 답의 `stop`이 true면 Unity가 멈춥니다."""
        job = self.job
        if not isinstance(data, dict) or job is None or not secrets.compare_digest(str(data.get("report_key", "")), job.report_key):
            return {"ok": False, "stop": True, "message": "어댑터가 모르는 작업입니다."}
        self._seen[job.instance] = time.monotonic()
        if job.ended:
            return {"ok": True, "stop": True, "message": "이미 끝난 작업입니다."}
        phase = str(data.get("phase", ""))
        if phase not in PHASES and phase not in END_PHASES:
            raise BridgeError(f"알 수 없는 단계입니다: {phase}")
        if phase in {"running", "completed"} and not job.approved:
            raise BridgeError("승인 기록이 없는데 실행했다는 보고가 왔습니다.")
        if phase == "approved" and job.stop_reason:
            # 취소와 승인이 엇갈리면 취소를 따릅니다. 승인으로 기록하지 않으므로 Unity는 움직이지 않습니다.
            return {"ok": True, "stop": True, "message": job.stop_reason}
        job.executor = "fake_unity" if data.get("executor") == "fake_unity" else "unity"
        job.approved = job.approved or phase == "approved"
        job.moved = job.moved or phase in {"running", "completed"}
        job.machine_connected = job.machine_connected or data.get("machine_connected") is True
        job.progress = min(1.0, max(job.progress, _number(data.get("progress")) or 0.0))
        for name in ("travelled_mm", "max_deviation_mm", "final_error_mm", "min_joint_margin_deg", "spindle_commanded_rpm", "executed_seconds"):
            value = _number(data.get(name))
            # Unity는 아직 모르는 값을 -1로 보냅니다.
            if value is not None and value >= 0:
                job.values[name] = round(value, 4)
        for name in ("origin_tcp_mm", "gantry_mm"):
            values = data.get(name)
            if isinstance(values, list) and len(values) == 3 and all(_number(item) is not None for item in values):
                job.values[name] = [round(float(item), 4) for item in values]
        self._add_trace(job, data.get("trace"), data.get("trace_offset"))
        message = str(data.get("message") or "")[:500]
        ahead = phase in END_PHASES or PHASES.index(phase) > PHASES.index(job.phase)
        if ahead:
            job.move_to(phase, message)
        elif phase == job.phase:
            job.message = message or job.message
            job.changed.set()
        return {"ok": True, "stop": bool(job.stop_reason) and not job.ended, "message": job.stop_reason}

    @staticmethod
    def _add_trace(job: UnityJob, flat: Any, offset: Any) -> None:
        """[초, x, y, z, 초, x, y, z, ...]로 온 새 점을 붙입니다. 다시 보낸 부분은 건너뜁니다."""
        if not isinstance(flat, list) or len(flat) % 4 or not isinstance(offset, int) or not 0 <= offset <= len(job.trace):
            return
        values = [_number(item) for item in flat]
        if any(value is None for value in values):
            return
        points = [[round(value, 3) for value in values[index:index + 4]] for index in range(0, len(values), 4)]  # type: ignore[arg-type]
        job.trace.extend(points[len(job.trace) - offset:])
        del job.trace[MAX_TRACE:]


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
