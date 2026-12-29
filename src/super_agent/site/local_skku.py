"""로컬 개발 모드에서 외부 SKKU 패키지의 HTTP 앱을 실행합니다."""
import argparse

import uvicorn

from agent_shared.config import load_config, project_path
from skku.app import create_skku_app
from skku.runtime.config import LlmConfig
from skku.runtime.llm import Llm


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
    # 한 PC에서 개발할 때는 성균관대 Agent도 메인 Supervisor와 같은 모델과 키를 씁니다.
    model = config.llm.supervisor_agent_model
    key = config.llm.keys.get(model.partition(":")[0]) if config.llm.work_llm_enabled else None
    llm = Llm(LlmConfig(model=model, url=config.llm.supervisor_agent_url, options=config.llm.supervisor_agent_kwargs, **({"key": key} if key else {})))
    uvicorn.run(create_skku_app(agent, llm=llm), host=agent.a2a.host, port=agent.a2a.port,
                log_level=config.supervisor.log_level.lower())


if __name__ == "__main__":
    main()
