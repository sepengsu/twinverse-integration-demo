"""로컬 개발 모드에서 외부 SKKU 패키지의 HTTP 앱을 실행합니다."""
import argparse

import uvicorn

from agent_shared.config import load_config, project_path
from skku.app import create_skku_app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--env-file")
    args = parser.parse_args()
    config = load_config(args.config, args.env_file)
    agent = config.require_agent("skku_robot")
    if agent.transport != "http":
        parser.error("원격 SKKU는 SKKU PC에서 실행하세요.")
    if agent.path_file:
        agent.path_file = project_path(agent.path_file)
    uvicorn.run(create_skku_app(agent), host=agent.a2a.host, port=agent.a2a.port,
                log_level=config.supervisor.log_level.lower())


if __name__ == "__main__":
    main()
