"""Kafka 요청·응답 토픽과 워커 상태를 조회합니다. 작업을 제출하거나 토픽을 수정하지 않습니다."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import logging
import math
from datetime import datetime
from pathlib import Path
from typing import Any

from aiokafka.admin import AIOKafkaAdminClient

from agent_shared.config import KAFKA_ROLES, AppConfig, load_config
from super_agent.supervisor.kafka_a2a_client import KafkaRequestReply
from super_agent.supervisor.registry import AgentRegistration


ROLES = KAFKA_ROLES


def topic_status(name: str, metadata: dict[str, Any] | None) -> dict[str, Any]:
    if metadata is None:
        return {"name": name, "ready": False, "reason": "missing_or_not_visible"}
    partitions = [{k: p.get(k) for k in ("partition", "leader", "replicas", "isr", "error_code")}
                  for p in metadata["partitions"]]
    ready = (metadata["error_code"] == 0 and bool(partitions) and all(
        p["error_code"] == 0 and isinstance(p["leader"], int) and p["leader"] >= 0 and p["leader"] in (p["isr"] or [])
        and set(p["replicas"] or []) == set(p["isr"]) for p in partitions))
    return {"name": name, "ready": ready, "partitions": partitions, "error_code": metadata["error_code"]}


async def inspect_topics(config: AppConfig) -> list[dict[str, Any]]:
    names = [config.agents[k].request_topic(k) for k in ROLES] + [config.kafka.reply_topic]
    admin = AIOKafkaAdminClient(**config.kafka.client_options())
    try:
        await admin.start()
        # 이름을 지정한 조회는 일부 브로커에서 없는 토픽을 자동 생성합니다.
        # 전체 메타데이터에서 필요한 토픽만 선택하고 다른 과제의 정보는 기록하지 않습니다.
        rows = {r["topic"]: r for r in await admin.describe_topics() if r["topic"] in names}
        return [topic_status(name, rows.get(name)) for name in names]
    finally:
        await admin.close()


def peer_status(role: str, reply: dict[str, Any]) -> dict[str, Any]:
    h = reply.get("health") or {}
    status = {"online": h.get("status") == "ok", "latency_ms": reply["latency_ms"]}
    if role == "skku_robot":
        capabilities = set(h.get("capabilities") or ())
        ready = h.get("execution_mode") == "plan_only" and {"slot_milling", "surface_path_planning"} <= capabilities
        return {**status, "online": status["online"] and ready, "capabilities": sorted(capabilities)}
    if role != "unist_task":
        return status
    unity = h.get("unity") or {}
    pose = unity.get("idle_pose") or {}
    rpm = pose.get("rpm")
    idle = (unity.get("connected") is True and unity.get("instances") == 1 and unity.get("transport") == "tcp"
            and unity.get("phase") == "idle" and unity.get("job") is None and unity.get("approval") == "local_operator"
            and h.get("machine_run_allowed") is False and type(pose.get("pending")) is int and pose["pending"] == 0
            and pose.get("paused") is False and type(rpm) in (float, int) and math.isfinite(rpm) and abs(rpm) <= .01)
    return {**status, "executor": unity.get("executor"), "instances": unity.get("instances"),
            "pending": pose.get("pending"), "rpm": rpm, "idle": idle, "unity_ready": idle and unity.get("executor") == "unity"}


async def ping_agents(config: AppConfig, shared: KafkaRequestReply | None = None) -> dict[str, Any]:
    hub = shared or KafkaRequestReply(config.kafka)

    async def probe(role: str) -> dict[str, Any]:
        endpoint = AgentRegistration.from_agent_config(role, config.agents[role]).endpoint
        try:
            return peer_status(role, await hub.ping(endpoint))
        except Exception as exc:
            return {"online": False, "reason": type(exc).__name__}

    if shared is None:
        await hub.link.start()
    try:
        return dict(zip(ROLES, await asyncio.gather(*(probe(role) for role in ROLES)), strict=True))
    finally:
        if shared is None:
            await hub.link.close()


async def check(config: AppConfig, ping: bool, shared: KafkaRequestReply | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {"checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                              "mode": "ping" if ping else "metadata", "topics_ready": False,
                              "round_trip": None, "unity_ready": None}
    report["settings"] = {
        "kafka": all(config.agents[role].enabled and config.agents[role].transport == "kafka" for role in ROLES),
        "simulation_only": not config.unist.allow_machine_run,
    }
    if not report["settings"]["kafka"]:
        report["error"] = "KafkaDisabled"
        return report
    try:
        async with asyncio.timeout(25):
            topics = report["topics"] = await inspect_topics(config)
        expected = {config.agents[role].request_topic(role) for role in ROLES} | {config.kafka.reply_topic}
        report["topics_ready"] = (len(expected) == len(ROLES) + 1 and {t["name"] for t in topics} == expected
                                  and all(t["ready"] for t in topics))
        if ping and report["topics_ready"] and all(report["settings"].values()):
            async with asyncio.timeout(25):
                agents = report["agents"] = await ping_agents(config, shared)
            report["round_trip"] = all(agents[r]["online"] for r in ROLES)
            report["unity_ready"] = report["round_trip"] and agents["unist_task"]["unity_ready"]
    except Exception as exc:
        report["error"] = type(exc).__name__
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--aws", action="store_true", required=True, help="이번 점검에 한해 Kafka 접속 허용")
    parser.add_argument("--env-file", default="site.env")
    parser.add_argument("--config", default="config/unist_visit.yaml")
    parser.add_argument("--ping", action="store_true", help="세 기관에 상태 조회만 전송하고 응답과 Unity 대기를 구분합니다.")
    parser.add_argument("--output", type=Path, help="주소와 세션 정보를 제외한 새 JSON 기록")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        config = load_config(args.config, args.env_file, site_mode="aws")
        if not config.kafka.bootstrap_servers.strip():
            print("site.env의 KAFKA_BOOTSTRAP_SERVERS에 현장 브로커 주소와 포트를 입력하세요.")
            return 1
        with contextlib.redirect_stdout(io.StringIO()):
            report = asyncio.run(check(config, args.ping))
    except (ValueError, OSError, KeyError) as exc:
        print(f"설정 확인 필요 ({type(exc).__name__})")
        return 1
    data = json.dumps(report, indent=2, ensure_ascii=False)
    print(data)
    if args.output:
        try:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(data + "\n")
        except OSError:
            print("점검 기록을 저장하지 못했습니다. 새 파일명과 경로를 확인하세요.")
            return 1
    if not report["topics_ready"] or "error" in report or not all(report["settings"].values()):
        return 1
    if args.ping and not report["round_trip"]:
        return 2
    if args.ping and not report["unity_ready"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
