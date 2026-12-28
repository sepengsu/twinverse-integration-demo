"""역할에 맞는 프로그램을 켭니다. 끝내려면 Ctrl+C를 누릅니다.

    uv run python -m super_agent.site.run main              한 PC에서 세 기관을 HTTP로 연결
    uv run python -m super_agent.site.run cau --aws         중앙대 PC
    uv run python -m super_agent.site.run unist --aws       UNIST PC
    uv run python -m super_agent.site.run main --aws        메인 PC, 성균관대와 대시보드
    uv run python -m super_agent.site.run main --practice   중앙대 없이 연습용 숫자로
    uv run python -m super_agent.site.run main --demo       중앙대 데모로 합성 가공 조건 비교
    uv run python -m super_agent.site.run main --gcode      UNIST에 넘길 G-code까지. Agent끼리 Kafka로 통신

메인 PC는 설정의 transport가 http인 기관을 함께 켜고 바로 부릅니다.
kafka인 기관은 다른 PC에 있는 것으로 보고 Kafka 서버를 거쳐 부릅니다.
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

from agent_shared.config import KafkaTransportConfig, SiteMode, load_config
from super_agent.supervisor.run_stack import ManagedProcess, _child_environment, _start_python_module, _stop_processes, _wait_http_ok


MODULES = {
    "cau_process": "cau.a2a_server",
    "skku_robot": "skku.app",
    "unist_task": "unist.agent_adapter",
    "supervisor": "super_agent.supervisor.app",
}


async def topics_ready(kafka: KafkaTransportConfig, names: list[str]) -> bool:
    """Kafka 서버에 통신 칸(Topic)이 없으면 물어보고 만듭니다. 다른 과제와 함께 쓰는 서버라 묻지 않고 만들지 않습니다."""
    admin = AIOKafkaAdminClient(**kafka.client_options())
    try:
        await admin.start()
        existing = await admin.list_topics()
        missing = [name for name in names if name not in existing]
        if not missing:
            return True
        print(f"Kafka 서버에 통신 칸이 없습니다: {', '.join(missing)}")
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
    parser = argparse.ArgumentParser(description="기본 실행은 로컬 HTTP입니다.", allow_abbrev=False)
    parser.add_argument("role", choices=["main", "cau", "unist"])
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--practice", action="store_true", help="중앙대를 부르지 않고 연습용 숫자를 씁니다(중앙대 답 아님).")
    backend.add_argument("--demo", action="store_true", help="중앙대 모의 에이전트로 합성 가공 조건을 비교합니다.")
    backend.add_argument("--gcode", action="store_true", help="연습용 숫자로 G-code를 만듭니다. 올리기와 실행은 사람이 합니다.")
    backend.add_argument("--aws", action="store_true", help="이번 실행에만 중앙대와 UNIST에 Kafka를 사용합니다.")
    parser.add_argument("--cau-away", action="store_true", help="--gcode와 함께 씁니다. 중앙대는 다른 PC에서 켭니다.")
    parser.add_argument("--configured", action="store_true", help="고급 설정. --aws와 함께 기존 혼합 구성과 백엔드를 사용합니다.")
    parser.add_argument("--config", default="config/unist_visit.yaml")
    parser.add_argument("--env-file", default="site.env")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    if args.cau_away and not args.gcode or args.gcode and args.role == "unist":
        parser.error("--gcode는 main과 cau에서, --cau-away는 --gcode와 함께 씁니다.")
    if not args.aws and (args.role != "main" and not args.gcode or args.configured):
        parser.error("다른 PC와 통신하려면 --aws를 명시하세요. 로컬은 main만 실행합니다.")
    mode: SiteMode = ("configured" if args.configured else "aws" if args.aws else "gcode" if args.gcode
                      else "practice" if args.practice else "local")
    env = _child_environment(args.config, args.env_file)
    env["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1", "localhost"]))
    env["TWINVERSE_SITE_MODE"] = mode
    try:
        config = load_config(args.config, args.env_file, site_mode=mode)
    except (OSError, KeyError, ValueError) as exc:
        print(f"설정 확인 필요 ({type(exc).__name__}). 시연 HTTP 주소는 127.0.0.1을 사용하세요.")
        return 1
    print({"local": "로컬 HTTP · AWS 연결 꺼짐", "practice": "로컬 HTTP · 고정값 연습",
           "gcode": "Kafka · 연습용 숫자로 G-code 만들기" if config.kafka.bootstrap_servers else "site.env에 Kafka 주소가 없어 이 PC 안에서 HTTP로 통신합니다.",
           "aws": "통합 Kafka · 중앙대 및 UNIST", "configured": "사용자 지정 구성"}[mode], flush=True)

    if args.role == "main":
        away = [name for name, agent in config.agents.items() if agent.transport == "kafka"]
        # G-code 모드는 이 PC에서 켠 프로그램끼리도 Kafka로 주고받습니다.
        here = [name for name in config.agents if name not in away or args.gcode and not (args.cau_away and name == "cau_process")] + ["supervisor"]
    else:
        away = here = [{"cau": "cau_process", "unist": "unist_task"}[args.role]]
        if config.agents[away[0]].transport != "kafka":
            parser.error("분산 역할에는 Kafka가 필요합니다. site.env의 KAFKA_BOOTSTRAP_SERVERS를 확인하세요.")
    if away:
        try:
            if not asyncio.run(topics_ready(config.kafka, [*(config.agents[name].request_topic(name) for name in away), config.kafka.reply_topic])):
                return 1
        except (KafkaError, ValueError) as exc:
            print(f"Kafka 서버를 쓸 수 없습니다: {exc}")
            return 1

    processes: list[ManagedProcess] = []
    try:
        for name in here:
            server = config.supervisor if name == "supervisor" else config.agents[name].a2a
            processes.append(_start_python_module(
                name, MODULES[name], env.copy(), config_file=args.config, env_file=args.env_file,
            ))
            _wait_http_ok(f"http://{server.host}:{server.port}/health", 60)
        if "unist_task" in here and config.unist.unity_transport == "tcp":
            print(f"Unity TCP/JSON 연결 127.0.0.1:{config.unist.unity_tcp_port}")
            print(f"이 PC의 다른 창에서 작업자 콘솔을 실행하세요. uv run python -m unist.operator --port {config.unist.unity_tcp_port}")
        if args.role == "main":
            dashboard = f"http://{config.supervisor.host}:{config.supervisor.port}/dashboard" + ("/work" if mode == "gcode" else "")
            print(f"\n{'가공 작업실' if mode == 'gcode' else '대시보드'}: {dashboard}")
            if args.cau_away:
                print("중앙대 PC에서는 .\\demo.cmd gcode cau 를 켭니다.")
            print("가공할 내용을 말로 적습니다. G-code는 화면의 버튼으로 UNIST에 넘깁니다." if mode == "gcode"
                  else "Unity에서 Play를 누른 뒤 대시보드에서 '작업 실행'을 누릅니다.")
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
