"""AWS에서는 메인 Supervisor만 실행하고 로컬 개발 모드에서는 SKKU도 실행합니다."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence

from agent_shared.config import load_config
from super_agent.site.check import check
from super_agent.supervisor import run_stack


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("role", choices=["main"])
    parser.add_argument("--aws", action="store_true", help="CAU, SKKU, UNIST에 Kafka를 사용합니다.")
    parser.add_argument("--config")
    parser.add_argument("--env-file")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    mode = "aws" if args.aws else "local"
    config_path = args.config or ("config/unist_visit.yaml" if args.aws else "config/agents.yaml")
    env_file = args.env_file or ("site.env" if args.aws else ".env")

    if args.aws:
        try:
            config = load_config(config_path, env_file, site_mode="aws")
            if not config.kafka.bootstrap_servers.strip():
                print("site.env의 KAFKA_BOOTSTRAP_SERVERS에 브로커 주소와 포트를 입력하세요.")
                return 1
            report = asyncio.run(check(config, ping=False))
        except (OSError, ValueError, KeyError) as exc:
            print(f"설정 파일과 기관별 A2A 설정을 확인하세요. ({type(exc).__name__})")
            return 1
        if not report["topics_ready"] or report.get("error"):
            print("Kafka 브로커와 토픽 4개의 상태를 확인하세요. .\\demo.cmd aws check")
            return 1
    flags = ["--config", config_path, "--env-file", env_file]
    if not args.no_browser:
        flags.append("--open-browser")
    return run_stack.main(flags, site_mode=mode)


if __name__ == "__main__":
    raise SystemExit(main())
