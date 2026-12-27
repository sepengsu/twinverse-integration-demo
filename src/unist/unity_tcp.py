"""UNIST PC 전용 TCP 서버. Unity는 함수 호출을 받고, 작업자는 별도 로컬 접속으로 승인합니다."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from typing import Any

from agent_shared.config import UnistSiteConfig
from unist.bridge import UnityBridge, UnityJob
from unist.controller import Controller, Pose
from unist.tcp_protocol import HOST, RPC_TIMEOUT, VERSION, ProtocolError, encode, exchange, receive, session_path


logger = logging.getLogger("a2a.unist.tcp")


class Peer:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, bridge: TcpUnityBridge, kind: str):
        self.reader, self.writer, self.bridge = reader, writer, bridge
        self.instance = secrets.token_hex(12)
        self.kind = kind
        self.seq = 0
        self.last_pose: Pose | None = None
        self.origin: Pose | None = None

    async def call(self, op: str, **parameters: Any) -> dict[str, Any]:
        if self.writer.is_closing():
            raise ConnectionError("Unity 연결이 닫혔습니다.")
        self.seq += 1
        try:
            reply = await exchange(self.reader, self.writer, {"id": self.seq, "op": op, **parameters},
                                   min(RPC_TIMEOUT, self.bridge.site.unity_lost_seconds))
            if type(reply.get("id")) is not int or reply["id"] != self.seq or type(reply.get("ok")) is not bool:
                raise ProtocolError("Unity의 응답 번호 또는 상태가 올바르지 않습니다.")
            if op == "state":
                if not reply["ok"]:
                    raise ProtocolError("Unity가 현재 상태를 반환하지 않았습니다.")
                self.last_pose = Pose.model_validate(reply)
            elif op == "stop" and reply["ok"]:
                self.last_pose = Pose.model_validate(reply)
            elif op == "stop":
                self.last_pose = None
            self.bridge._seen[self.instance] = time.monotonic()
            return reply
        except BaseException:
            # 응답을 잃은 명령은 재시도하지 않습니다. Unity는 연결 종료 시 자신의 대기열을 정지합니다.
            self.writer.close()
            raise


class TcpUnityBridge(UnityBridge):
    def __init__(self, site: UnistSiteConfig):
        super().__init__(site)
        self.token = secrets.token_urlsafe(32)
        self.path = session_path(site.unity_tcp_port)
        self.server: asyncio.Server | None = None
        self.peers: dict[str, Peer] = {}
        self.connections: set[asyncio.StreamWriter] = set()
        self.tasks: set[asyncio.Task] = set()
        self.control: Controller | None = None
        self.wake = asyncio.Event()

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.accept, HOST, self.site.unity_tcp_port)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            scratch = self.path.with_suffix(f".{secrets.token_hex(8)}.tmp")
            fd = os.open(scratch, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"token": self.token}, f)
            os.replace(scratch, self.path)
        except BaseException:
            self.server.close()
            await self.server.wait_closed()
            raise
        logger.info("Unity TCP/JSON 대기 %s:%s", HOST, self.site.unity_tcp_port)

    async def close(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        if job := self.active_job:
            job.stop_reason = "UNIST 에이전트가 종료됩니다."
            self.wake.set()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1.0):
                    while not job.ended:
                        await asyncio.sleep(.03)
        for writer in list(self.connections):
            writer.close()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        with contextlib.suppress(OSError, ValueError):
            if json.loads(self.path.read_text(encoding="utf-8"))["token"] == self.token:
                self.path.unlink()

    def health(self) -> dict[str, Any]:
        peers = self.instances
        peer = self.peers.get(peers[0]) if len(peers) == 1 else None
        pose = peer.last_pose if peer and not self.active_job else None
        return {**super().health(), "transport": "tcp", "phase": self.active_job.phase if self.active_job else "idle",
                "idle_pose": pose.model_dump(include={"pending", "rpm", "paused"}) if pose else None,
                "port": self.site.unity_tcp_port, "approval": "local_operator"}

    def offer(self, job: UnityJob) -> None:
        super().offer(job)
        job.executor = self.peers[job.instance].kind
        self.wake.set()

    def operator(self, request: dict[str, Any]) -> dict[str, Any]:
        job = self.active_job
        op = request.get("op")
        peer = self.peers.get(self.instances[0]) if len(self.instances) == 1 else None
        if op == "reset_origin":
            if job or not peer:
                return {"ok": False, "error": "Unity가 하나 연결된 대기 상태에서 원점을 초기화하세요."}
            peer.origin = None
            return {"ok": True, "message": "다음 작업을 승인할 때 현재 TCP를 원점으로 지정합니다."}
        if op == "status":
            out = {"ok": True, **self.health(), "pose": peer.last_pose.model_dump() if peer and peer.last_pose else None}
            out["origin"] = peer.origin.tcp if peer and peer.origin else None
            if not job and self.job:
                out["last"] = {"request_id": self.job.request.request_id, "phase": self.job.phase, "message": self.job.message,
                               **{k: self.job.values.get(k) for k in
                                  ("final_error_mm", "stop_confirmed", "pending_after_stop", "rpm_after_stop")}}
            if job:
                req = job.request
                out["job"].update(
                    ticket=job.report_key, path_id=req.path_id, global_task_id=req.global_task_id,
                    origin_tcp_mm=job.values.get("origin_tcp_mm"), min_joint_margin_deg=job.values.get("min_joint_margin_deg"),
                    feed_rate_mm_min=req.feed_rate_mm_min, spindle_speed_rpm=req.spindle_speed_rpm,
                    path_length_mm=round(req.path_length_mm(), 3), count=len(req.targets),
                    targets_mm=[t.position for t in req.targets] if len(req.targets) <= 64 else [],
                    bounds_mm=[[min(v), max(v)] for v in zip(*(t.position for t in req.targets))],
                    notes=[str(v)[:150] for v in req.notes[:3]], message=job.message,
                )
            return out
        if (not job or request.get("request_id") != job.request.request_id or
                not secrets.compare_digest(str(request.get("ticket", "")).encode(), job.report_key.encode())):
            return {"ok": False, "error": "종료되었거나 다른 작업입니다."}
        if request.get("fake_only") and job.executor != "fake_unity":
            return {"ok": False, "error": "실제 Unity 연결에서는 자동 승인을 받지 않습니다."}
        if op == "stop":
            job.stop_reason = "UNIST 작업자가 중지했습니다."
            job.changed.set()
        elif (op in ("approve", "reject") and job.phase == "waiting_approval" and self.control
              and self.control.job is job and not self.control.decision and not job.stop_reason):
            self.control.decision = op
        else:
            return {"ok": False, "error": "지금은 해당 작업에 응답할 수 없습니다."}
        return {"ok": True, "request_id": job.request.request_id, "accepted": op}

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self.tasks.add(task)
        self.connections.add(writer)
        peer = None
        try:
            hello = await asyncio.wait_for(receive(reader), RPC_TIMEOUT)
            if hello.get("v") != VERSION or not secrets.compare_digest(str(hello.get("token", "")).encode(), self.token.encode()):
                raise ProtocolError("등록되지 않은 연결입니다.")
            if hello.get("role") == "operator":
                writer.write(encode(self.operator(hello)))
                await writer.drain()
                return
            if hello.get("role") != "unity" or hello.get("scene") != self.site.scene_id:
                raise ProtocolError("Unity 역할 또는 씬 이름이 다릅니다.")
            kind = hello.get("executor")
            if kind not in ("unity", "fake_unity"):
                raise ProtocolError("알 수 없는 실행기입니다.")
            peer = Peer(reader, writer, self, kind)
            self.peers[peer.instance] = peer
            await peer.call("state")
            self.scene, self.executor = self.site.scene_id, kind
            while not writer.is_closing():
                job = self.active_job
                if job and job.instance == peer.instance:
                    job.executor = kind
                    self.control = Controller(peer, job, self.site, lambda: self.instances == [peer.instance])
                    try:
                        await self.control.run()
                    finally:
                        self.control = None
                else:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.wake.wait(), .25)
                    self.wake.clear()
                    if not self.active_job or self.active_job.instance != peer.instance:
                        await peer.call("state")
        except (OSError, EOFError, ValueError, TimeoutError) as exc:
            logger.info("로컬 TCP 연결 종료 (%s)", type(exc).__name__)
        finally:
            if peer:
                self.peers.pop(peer.instance, None)
                self._seen.pop(peer.instance, None)
                if (job := self.active_job) and job.instance == peer.instance:
                    job.move_to("stopped" if job.stop_reason else "failed",
                                "Unity TCP 연결 또는 응답을 잃었습니다. 정지 상태를 확인한 후 새 작업을 요청하세요.")
                if not self.peers:
                    self.scene, self.executor = "", "none"
                elif len(self.peers) == 1:
                    self.executor = next(iter(self.peers.values())).kind
            self.connections.discard(writer)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.tasks.discard(task)
