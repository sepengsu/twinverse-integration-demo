"""역할에 맞는 프로그램을 켭니다. 끝내려면 Ctrl+C를 누릅니다.

    uv run python -m super_agent.site.run main              메인 PC: 성균관대, UNIST, 대시보드
    uv run python -m super_agent.site.run cau               중앙대 PC
    uv run python -m super_agent.site.run unist             UNIST PC가 메인 PC와 따로 있을 때
    uv run python -m super_agent.site.run main --practice   중앙대 없이 연습용 숫자로

메인 PC는 설정의 transport가 http인 기관을 함께 켜고 바로 부릅니다.
kafka인 기관은 다른 PC에 있는 것으로 보고 AWS 서버를 거쳐 부릅니다.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
import webbrowser
from collections.abc import Sequence

from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import KafkaError, for_code

from agent_shared.config import KafkaTransportConfig, load_config
from super_agent.supervisor.run_stack import ManagedProcess, _child_environment, _start_python_module, _stop_processes, _wait_http_ok


MODULES = {
    "cau_process": "cau.a2a_server",
    "skku_robot": "skku.app",
    "unist_task": "unist.agent_adapter",
    "supervisor": "super_agent.supervisor.app",
}


async def topics_ready(kafka: KafkaTransportConfig, names: list[str]) -> bool:
    """AWS 서버에 통신 칸(Topic)이 없으면 물어보고 만듭니다. 다른 과제와 함께 쓰는 서버라 묻지 않고 만들지 않습니다."""
    admin = AIOKafkaAdminClient(**kafka.client_options())
    try:
        await admin.start()
        existing = await admin.list_topics()
        missing = [name for name in names if name not in existing]
        if not missing:
            return True
        print(f"AWS 서버에 통신 칸이 없습니다: {', '.join(missing)}")
        if input("지금 만들까요? 처음 한 번만 하면 됩니다. [y/n]: ").strip().lower() not in ("y", "ㅛ"):
            print("통신 칸이 없으면 다른 PC와 이어지지 않아 여기서 멈춥니다.")
            return False
        response = await admin.create_topics([NewTopic(name, num_partitions=1, replication_factor=1) for name in missing])
        for name, code, *_ in response.topic_errors:
            if code:
                raise for_code(code)(name)
        return True
    finally:
        await admin.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="역할에 맞는 프로그램을 켭니다.")
    parser.add_argument("role", choices=["main", "cau", "unist"])
    parser.add_argument("--practice", action="store_true", help="중앙대를 부르지 않고 연습용 숫자를 씁니다(중앙대 답 아님).")
    parser.add_argument("--config", default="config/unist_visit.yaml")
    parser.add_argument("--env-file", default="site.env")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    # 프록시가 설정된 학교 PC에서도 이 PC 안의 통신은 바로 하게 합니다.
    os.environ["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1", "localhost"]))
    if args.practice:
        os.environ.update(CAU_TRANSPORT="http", CAU_BACKEND="dummy")
    if args.role != "main":
        os.environ[f"{args.role.upper()}_TRANSPORT"] = "kafka"
    config = load_config(args.config, args.env_file)

    if args.role == "main":
        away = [name for name, agent in config.agents.items() if agent.transport == "kafka"]
        here = [name for name in config.agents if name not in away] + ["supervisor"]
    else:
        away = here = [{"cau": "cau_process", "unist": "unist_task"}[args.role]]
    if away:
        try:
            if not asyncio.run(topics_ready(config.kafka, [*(config.agents[name].request_topic(name) for name in away), config.kafka.reply_topic])):
                return 1
        except (KafkaError, ValueError) as exc:
            print(f"AWS 서버를 쓸 수 없습니다: {exc}")
            return 1

    processes: list[ManagedProcess] = []
    try:
        for name in here:
            server = config.supervisor if name == "supervisor" else config.agents[name].a2a
            processes.append(_start_python_module(
                name, MODULES[name], _child_environment(args.config, args.env_file), config_file=args.config, env_file=args.env_file,
            ))
            _wait_http_ok(f"http://{server.host}:{server.port}/health", 60)
        if args.role == "main":
            dashboard = f"http://{config.supervisor.host}:{config.supervisor.port}/dashboard"
            print(f"\n대시보드: {dashboard}\nUnity에서 Play를 누른 뒤 대시보드에서 '작업 실행'을 누릅니다.")
            if not args.no_browser:
                webbrowser.open(dashboard)
        print("이 창은 끝날 때까지 켜 둡니다. 끝내려면 Ctrl+C를 누릅니다.", flush=True)
        while all(item.process.poll() is None for item in processes):
            time.sleep(1)
        dead = ", ".join(item.name for item in processes if item.process.poll() is not None)
        print(f"{dead} 프로그램이 꺼져 모두 끝냅니다. 이유는 위 기록에 있습니다.", flush=True)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        _stop_processes(processes)


if __name__ == "__main__":
    raise SystemExit(main())
