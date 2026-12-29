"""YAML and environment based configuration for Super Agent.

Precedence, from highest to lowest:
1. Operating-system environment variables
2. Values loaded from the selected .env file
3. YAML configuration
4. Pydantic model defaults
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal, Mapping

import yaml
from dotenv import dotenv_values
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, PositiveFloat, SecretStr, model_validator


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_FILE = PROJECT_ROOT / "config" / "agents.yaml"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"


class A2AEndpointConfig(BaseModel):
    """Connection information for an A2A agent endpoint."""

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(default=9000, ge=1, le=65535)
    base_url: AnyHttpUrl | None = None
    path_prefix: str = ""
    timeout_seconds: PositiveFloat = 60.0
    retries: int = Field(default=2, ge=0)
    streaming: bool = False
    # 값을 넣으면 요청을 먼저 접수시키고 이 간격으로 상태를 물어봅니다. 승인을 기다리는 긴 작업에 씁니다.
    poll_interval_seconds: PositiveFloat | None = None

    @model_validator(mode="after")
    def normalize_path_prefix(self) -> "A2AEndpointConfig":
        if self.path_prefix and not self.path_prefix.startswith("/"):
            self.path_prefix = f"/{self.path_prefix}"
        if self.path_prefix == "/":
            self.path_prefix = ""
        return self

    def base_url_string(self) -> str:
        if self.base_url is not None:
            return str(self.base_url).rstrip("/")
        return f"http://{self.host}:{self.port}"

    def interface_url(self) -> str:
        return f"{self.base_url_string()}{self.path_prefix}"


class BackendConfig(BaseModel):
    """Backend adapter selection for an agent."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["mcp", "rest", "mqtt", "a2a", "llm", "unity"] = "a2a"


class McpEndpointConfig(BaseModel):
    """Connection information for an MCP server used by an agent."""

    model_config = ConfigDict(extra="forbid")

    transport: Literal["streamable-http", "sse", "stdio", "kafka"] = "streamable-http"
    url: AnyHttpUrl | None = None
    timeout_seconds: PositiveFloat = 60.0

    @model_validator(mode="after")
    def require_url_for_network_transport(self) -> "McpEndpointConfig":
        if self.transport in {"streamable-http", "sse"} and self.url is None:
            raise ValueError(f"MCP URL is required for {self.transport} transport")
        return self


class AgentConfig(BaseModel):
    """A2A agent and its optional downstream MCP endpoint."""

    model_config = ConfigDict(extra="forbid")

    name: str
    enabled: bool = True
    mode: Literal["remote"] = "remote"
    description: str = ""
    capabilities: list[str] = Field(default_factory=list)
    a2a: A2AEndpointConfig
    backend: BackendConfig = Field(default_factory=BackendConfig)
    mcp: McpEndpointConfig | None = None
    # 성균관대 경로를 직접 만들지 않고 파일(x,y,z mm)에서 읽을 때만 적습니다.
    path_file: Path | None = None
    # http: 주소로 바로 부름, kafka: 다른 PC에 있어 AWS 서버를 거쳐 부름
    transport: Literal["http", "kafka"] = "http"
    kafka_request_topic: str = ""

    def request_topic(self, agent_id: str) -> str:
        return self.kafka_request_topic or f"a2a.{agent_id}.request"


class SupervisorConfig(BaseModel):
    """Local server settings for the orchestrating agent."""

    model_config = ConfigDict(extra="forbid")

    name: str = "super-agent"
    mode: Literal["autonomous", "scenario"] = "autonomous"
    host: str = "127.0.0.1"
    port: int = Field(default=9000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    request_timeout_seconds: PositiveFloat = 60.0
    # 폴더를 적으면 끝난 작업의 통신 기록과 결과를 작업마다 JSON 파일로 남깁니다.
    record_dir: Path | None = None


class RegistryConfig(BaseModel):
    """Capability registry behavior."""

    model_config = ConfigDict(extra="forbid")

    allow_first_candidate_for_duplicates: bool = False


class PilotConfig(BaseModel):
    """Pilot workflow defaults that should stay configurable."""

    model_config = ConfigDict(extra="forbid")

    default_source: str = "InputStation"


class LlmConfig(BaseModel):
    """Twinverse-compatible supervisor LLM settings.

    The env variable names intentionally match Twinverse MCP Client:
    SUPERVISOR_AGENT_MODEL and SUPERVISOR_AGENT_KWARGS.
    """

    model_config = ConfigDict(extra="forbid")

    supervisor_agent_model: str = "openrouter:anthropic/claude-sonnet-5.6"
    supervisor_agent_kwargs: dict[str, Any] = Field(default_factory=lambda: {"reasoning_effort": "low"})
    work_llm_enabled: bool = False
    supervisor_agent_url: str = ""
    keys: dict[str, SecretStr] = Field(default_factory=dict, exclude=True)


class KafkaEventsConfig(BaseModel):
    """Optional broker-backed copy of redacted workflow events."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    bootstrap_servers: str = "127.0.0.1:19092"
    topic: str = Field(default="a2a.workflow.events", min_length=1, max_length=249, pattern=r"^[a-zA-Z0-9._-]+$")
    queue_capacity: int = Field(default=1000, ge=1, le=10000)
    max_record_bytes: int = Field(default=262144, ge=1024, le=900000)


class KafkaTransportConfig(BaseModel):
    """다른 PC의 기관을 부를 때 거치는 AWS 서버(Kafka)."""

    model_config = ConfigDict(extra="forbid")

    bootstrap_servers: str = ""
    reply_topic: str = "a2a.supervisor.reply"
    first_reply_timeout_seconds: PositiveFloat = 20.0
    # 기관은 일하는 동안에도 10초마다 답합니다. 이 시간 동안 소식이 없으면 끊긴 것으로 봅니다.
    idle_reply_timeout_seconds: PositiveFloat = 25.0

    def client_options(self) -> dict[str, Any]:
        if not self.bootstrap_servers.strip():
            raise ValueError("서버 주소가 없습니다. site.env의 KAFKA_BOOTSTRAP_SERVERS에 적으세요.")
        return {"bootstrap_servers": self.bootstrap_servers.strip(), "request_timeout_ms": 15_000}


class UnistLimits(BaseModel):
    """UNIST 장비가 받는 범위. 좌표는 작업 원점 기준 mm이고 z는 위쪽이 +입니다."""

    model_config = ConfigDict(extra="forbid")

    x_min_mm: float = -30.0
    x_max_mm: float = 30.0
    y_min_mm: float = -15.0
    y_max_mm: float = 15.0
    # 0이면 작업자가 원점으로 잡은 높이 아래로 내려가는 경로를 받지 않습니다.
    z_min_mm: float = 0.0
    z_max_mm: float = 40.0
    max_feed_mm_min: PositiveFloat = 600.0
    max_spindle_rpm: PositiveFloat = 18000.0
    max_targets: int = Field(default=400, ge=2, le=5000)


class UnistSiteConfig(BaseModel):
    """UNIST 작업 요청에 사용하는 식별자와 허용 범위."""

    model_config = ConfigDict(extra="forbid")

    limits: UnistLimits = Field(default_factory=UnistLimits)
    scene_id: str = "GantryRobotArm"
    robot_id: str = "unist_gantry_5axis"
    # 메인 PC는 원격 요청의 범위만 검사합니다. 작업자 승인은 UNIST에서 처리합니다.
    allow_machine_run: bool = False
    aarb_url: str = ""
    aarb_token: SecretStr = Field(default=SecretStr(""), exclude=True)


class AppConfig(BaseModel):
    """Validated application configuration."""

    model_config = ConfigDict(extra="forbid")

    environment: Literal["development", "test", "production"] = "development"
    supervisor: SupervisorConfig = Field(default_factory=SupervisorConfig)
    registry: RegistryConfig = Field(default_factory=RegistryConfig)
    pilot: PilotConfig = Field(default_factory=PilotConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    kafka_events: KafkaEventsConfig = Field(default_factory=KafkaEventsConfig)
    kafka: KafkaTransportConfig = Field(default_factory=KafkaTransportConfig)
    unist: UnistSiteConfig = Field(default_factory=UnistSiteConfig)
    agents: dict[str, AgentConfig] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_super_agent_key(cls, data: Any) -> Any:
        if isinstance(data, dict) and "super_agent" in data:
            data = dict(data)
            legacy = data.pop("super_agent")
            if "supervisor" not in data:
                data["supervisor"] = legacy
            elif isinstance(data["supervisor"], dict) and isinstance(legacy, dict):
                data["supervisor"] = {**data["supervisor"], **legacy}
        return data

    @property
    def super_agent(self) -> SupervisorConfig:
        """Backward-compatible alias for older tests/scripts."""

        return self.supervisor

    def enabled_agents(self) -> dict[str, AgentConfig]:
        return {key: agent for key, agent in self.agents.items() if agent.enabled}

    def require_agent(self, agent_id: str) -> AgentConfig:
        try:
            return self.agents[agent_id]
        except KeyError as exc:
            raise KeyError(f"Agent is not configured: {agent_id}") from exc


ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "SUPERVISOR_MODE": ("supervisor", "mode"),
    "SKKU_AGENT_URL": ("agents", "skku_robot", "a2a", "base_url"),
    "SKKU_AGENT_HOST": ("agents", "skku_robot", "a2a", "host"),
    "SKKU_AGENT_PORT": ("agents", "skku_robot", "a2a", "port"),
    "TWINVERSE_MCP_URL": ("agents", "skku_robot", "mcp", "url"),
    "TWINVERSE_MCP_TIMEOUT_SECONDS": ("agents", "skku_robot", "mcp", "timeout_seconds"),
    "CAU_AGENT_URL": ("agents", "cau_process", "a2a", "base_url"),
    "CAU_AGENT_HOST": ("agents", "cau_process", "a2a", "host"),
    "CAU_AGENT_PORT": ("agents", "cau_process", "a2a", "port"),
    "WORK_LLM_ENABLED": ("llm", "work_llm_enabled"),
    "SUPERVISOR_AGENT_URL": ("llm", "supervisor_agent_url"),
    **{f"{name.upper()}_API_KEY": ("llm", "keys", name) for name in ("openrouter", "openai", "google", "anthropic")},
    "AARB_URL": ("unist", "aarb_url"),
    "AARB_TOKEN": ("unist", "aarb_token"),
    "SUPERVISOR_AGENT_MODEL": ("llm", "supervisor_agent_model"),
    "SUPERVISOR_AGENT_KWARGS": ("llm", "supervisor_agent_kwargs"),
    "CAU_TRANSPORT": ("agents", "cau_process", "transport"),
    "SKKU_PATH_FILE": ("agents", "skku_robot", "path_file"),
    "UNIST_TRANSPORT": ("agents", "unist_task", "transport"),
    "UNIST_ALLOW_MACHINE_RUN": ("unist", "allow_machine_run"),
    "KAFKA_BOOTSTRAP_SERVERS": ("kafka", "bootstrap_servers"),
}

ENV_PREFIXES = ("SUPER_AGENT_",)
RESERVED_ENV_KEYS = {
    "SUPER_AGENT_CONFIG_FILE",
    "SUPER_AGENT_ENV_FILE",
}


def project_path(path: Path) -> Path:
    """설정에 상대 경로로 적은 파일은 프로젝트 폴더에서 찾습니다."""

    return path if path.is_absolute() else PROJECT_ROOT / path


def _parse_env_value(value: str) -> Any:
    """Use YAML scalar parsing so booleans and numbers keep their types."""

    parsed = yaml.safe_load(value)
    return value if parsed is None and value.strip().lower() != "null" else parsed


def _set_nested(target: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    current = target
    for part in path[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    current[path[-1]] = value


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with path.open("r", encoding="utf-8") as stream:
        data = yaml.safe_load(stream) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Configuration root must be a mapping: {path}")
    return data


def _combined_environment(env_file: Path | None) -> dict[str, str]:
    # .env를 읽은 뒤 실제 프로세스 환경 변수를 덮어 적용합니다.
    values: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        values.update({key: value for key, value in dotenv_values(env_file).items() if value is not None})
    values.update(os.environ)
    return values


def _apply_environment_overrides(data: dict[str, Any], environment: Mapping[str, str]) -> None:
    # CAU_AGENT_URL 같은 짧은 별칭을 먼저 적용합니다.
    # 같은 값을 범용 중첩 변수로도 지정했다면 그 값이 마지막에 적용됩니다.
    for key, path in ENV_ALIASES.items():
        # 이전 site.env의 기관별 별칭으로 등록되지 않은 Agent를 만들지 않습니다.
        if path[0] == "agents" and path[1] not in data.get("agents", {}):
            continue
        if key in environment:
            raw = environment[key]
            _set_nested(data, path, raw if key.endswith(("_API_KEY", "_TOKEN")) else _parse_env_value(raw))

    for key, value in environment.items():
        if key in RESERVED_ENV_KEYS:
            continue
        for prefix in ENV_PREFIXES:
            if key.startswith(prefix):
                suffix = key.removeprefix(prefix)
                path = tuple(part.lower() for part in suffix.split("__") if part)
                if path:
                    _set_nested(data, path, _parse_env_value(value))
                break


SiteMode = Literal["local", "aws", "configured"]
KAFKA_ROLES = ("cau_process", "skku_robot", "unist_task")


def _apply_site_mode(data: dict[str, Any], mode: str) -> None:
    if mode == "configured":
        return
    if mode not in ("local", "aws"):
        raise ValueError("지원하지 않는 실행 모드입니다.")
    for role, agent in data["agents"].items():
        remote = mode == "aws" and role in KAFKA_ROLES
        agent["transport"] = "kafka" if remote else "http"
    data.setdefault("unist", {})["allow_machine_run"] = False
    data["kafka_events"] = {"enabled": False}
    if mode == "local":
        data.setdefault("kafka", {})["bootstrap_servers"] = ""


def load_config(
    config_file: str | Path | None = None,
    env_file: str | Path | None = None,
    *,
    site_mode: SiteMode | None = None,
) -> AppConfig:
    """YAML을 읽고 .env·환경 변수로 덮은 뒤 전체 설정을 검증합니다."""

    env_selector = os.getenv("SUPER_AGENT_ENV_FILE")
    initial_env_path = Path(env_file) if env_file is not None else Path(env_selector or DEFAULT_ENV_FILE)
    environment = _combined_environment(initial_env_path)

    selected_config = (
        config_file
        or environment.get("SUPER_AGENT_CONFIG_FILE")
        or DEFAULT_CONFIG_FILE
    )
    config_path = Path(selected_config)
    if not config_path.is_absolute():
        config_path = PROJECT_ROOT / config_path

    data = _read_yaml(config_path)
    _apply_environment_overrides(data, environment)
    # The parent sets this per child only. A stored site.env cannot select AWS.
    mode = site_mode or os.environ.get("TWINVERSE_SITE_MODE")
    if mode:
        _apply_site_mode(data, mode)
    config = AppConfig.model_validate(data)
    if mode in ("local", "aws"):
        hosts = {"127.0.0.1", "localhost"}
        if config.supervisor.host not in hosts or any(
            a.a2a.host not in hosts or (a.a2a.base_url and (
                a.a2a.base_url.host not in hosts or a.a2a.base_url.scheme != "http"
            )) for a in config.agents.values()
        ):
            raise ValueError("로컬 HTTP 주소를 127.0.0.1 또는 localhost로 지정하세요.")
    return config


def main() -> None:
    """Print the effective validated configuration for diagnostics."""

    config = load_config()
    print(json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
