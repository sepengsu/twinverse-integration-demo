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

    type: Literal["dummy", "demo", "mcp", "rest", "mqtt", "a2a", "llm", "unity"] = "dummy"


class DummyBackendConfig(BaseModel):
    """Fixture-backed dummy backend settings."""

    model_config = ConfigDict(extra="forbid")

    fixture_file: Path = Path("config/fixtures/cau_process_plan.yaml")

    def resolved_fixture_file(self, root: Path = PROJECT_ROOT) -> Path:
        return self.fixture_file if self.fixture_file.is_absolute() else root / self.fixture_file


class CauLlmConfig(BaseModel):
    """중앙대 LLM Agent의 주소. 프롬프트, API 키, 모델은 중앙대가 관리합니다."""

    model_config = ConfigDict(extra="forbid")

    target: str = "http://127.0.0.1:8100"
    timeout_seconds: PositiveFloat = 180.0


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
    mode: Literal["dummy", "remote"] = "remote"
    description: str = ""
    capabilities: list[str] = Field(default_factory=list)
    a2a: A2AEndpointConfig
    backend: BackendConfig = Field(default_factory=BackendConfig)
    dummy: DummyBackendConfig = Field(default_factory=DummyBackendConfig)
    mcp: McpEndpointConfig | None = None
    llm: CauLlmConfig = Field(default_factory=CauLlmConfig)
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
    # 비우면 위 모델의 제공자 주소를 씁니다. 다른 서버의 OpenAI 호환 주소를 쓸 때만 적습니다.
    supervisor_agent_url: str = ""
    # 제공자별 API 키. 없으면 Supervisor는 LLM 없이 정해진 규칙으로 움직입니다.
    keys: dict[str, SecretStr] = Field(default_factory=dict)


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
    """UNIST PC에서 정하는 값. 실제 장비를 움직이는 요청은 기본으로 거절합니다."""

    model_config = ConfigDict(extra="forbid")

    limits: UnistLimits = Field(default_factory=UnistLimits)
    scene_id: str = "GantryRobotArm"
    robot_id: str = "unist_gantry_5axis"
    # gcode: Unity에 직접 연결하지 않고, 사람이 G-code를 UNIST Agent에 넘깁니다.
    unity_transport: Literal["tcp", "http", "gcode"] = "tcp"
    unity_tcp_port: int = Field(default=9103, ge=1024, le=65535)
    approval_timeout_seconds: PositiveFloat = 300.0
    allow_machine_run: bool = False
    spindle_on_machine: bool = False
    # 이 시간 동안 Unity가 답하지 않으면 작업을 실패로 끝냅니다.
    unity_lost_seconds: PositiveFloat = 15.0
    # G-code를 올릴 UNIST의 AARB 서버. 주소와 토큰은 site.env에만 적습니다.
    aarb_url: str = ""
    aarb_token: SecretStr = SecretStr("")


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
    "SKKU_AGENT_URL": ("agents", "skku_robot", "a2a", "base_url"),
    "SKKU_AGENT_HOST": ("agents", "skku_robot", "a2a", "host"),
    "SKKU_AGENT_PORT": ("agents", "skku_robot", "a2a", "port"),
    "TWINVERSE_MCP_URL": ("agents", "skku_robot", "mcp", "url"),
    "TWINVERSE_MCP_TIMEOUT_SECONDS": ("agents", "skku_robot", "mcp", "timeout_seconds"),
    "CAU_AGENT_URL": ("agents", "cau_process", "a2a", "base_url"),
    "CAU_AGENT_HOST": ("agents", "cau_process", "a2a", "host"),
    "CAU_AGENT_PORT": ("agents", "cau_process", "a2a", "port"),
    "SUPERVISOR_AGENT_MODEL": ("llm", "supervisor_agent_model"),
    "SUPERVISOR_AGENT_KWARGS": ("llm", "supervisor_agent_kwargs"),
    "SUPERVISOR_AGENT_URL": ("llm", "supervisor_agent_url"),
    **{f"{name.upper()}_API_KEY": ("llm", "keys", name) for name in ("openrouter", "openai", "google", "anthropic")},
    "CAU_TRANSPORT": ("agents", "cau_process", "transport"),
    "CAU_BACKEND": ("agents", "cau_process", "backend", "type"),
    "CAU_LLM_TARGET": ("agents", "cau_process", "llm", "target"),
    "SKKU_PATH_FILE": ("agents", "skku_robot", "path_file"),
    "UNIST_TRANSPORT": ("agents", "unist_task", "transport"),
    "UNIST_UNITY_TRANSPORT": ("unist", "unity_transport"),
    "UNIST_UNITY_TCP_PORT": ("unist", "unity_tcp_port"),
    "UNIST_ALLOW_MACHINE_RUN": ("unist", "allow_machine_run"),
    "UNIST_SPINDLE_ON_MACHINE": ("unist", "spindle_on_machine"),
    "AARB_URL": ("unist", "aarb_url"),
    "AARB_TOKEN": ("unist", "aarb_token"),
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
        if key in environment:
            _set_nested(data, path, _parse_env_value(environment[key]))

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


SiteMode = Literal["local", "practice", "gcode", "aws", "configured"]


def _apply_site_mode(data: dict[str, Any], mode: str, *, real_cau: bool = False) -> None:
    """Apply the launcher choice last, including in each child process."""
    if mode == "configured":  # Explicit opt-in for custom, mixed-site deployments.
        return
    if mode not in ("local", "practice", "gcode", "aws"):
        raise ValueError("잘못된 시연 모드입니다.")
    agents, gcode = data["agents"], mode == "gcode"
    if gcode:
        # UNIST 쪽은 UNIST Agent가 맡으므로 우리 UNIST 프로그램은 켜지 않습니다.
        agents.pop("unist_task", None)
    # G-code 모드는 site.env에 Kafka 주소가 있으면 Agent끼리 모두 Kafka로 주고받습니다.
    server = str(data.get("kafka", {}).get("bootstrap_servers", "")).strip()
    for role, agent in agents.items():
        remote = bool(server) if gcode else mode == "aws" and role in {"cau_process", "unist_task"}
        agent["transport"] = "kafka" if remote else "http"
    # 중앙대 데모의 합성 조건은 트윈에만 쓰므로, 실제 장비로 갈 수 있는 G-code에는 중앙대 Agent의 답이나 연습용 숫자를 씁니다.
    agents["cau_process"]["backend"] = {"type": "llm" if gcode and real_cau else "dummy" if gcode or mode == "practice" else "demo"}
    data.setdefault("unist", {}).update(unity_transport="gcode" if gcode else "tcp", allow_machine_run=False, spindle_on_machine=False)
    if gcode:
        # G-code의 0점은 UNIST 판재의 왼쪽 위 모서리입니다. 화면의 처음 범위를 시편 안으로 잡습니다.
        data["unist"].setdefault("limits", {}).update(x_min_mm=0, x_max_mm=60, y_min_mm=0, y_max_mm=30)
    data["kafka_events"] = {"enabled": False}
    if mode not in ("aws", "gcode"):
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
        # 중앙대 Agent의 주소를 적은 PC에서만 그 Agent에 묻습니다.
        _apply_site_mode(data, mode, real_cau=bool(environment.get("CAU_LLM_TARGET")))
    cau = data.get("agents", {}).get("cau_process", {})
    if cau.get("backend", {}).get("type") == "demo":
        cau["capabilities"] = ["process_planning", "equipment_selection", "process_information"]
    config = AppConfig.model_validate(data)
    if mode in ("local", "practice", "gcode", "aws"):
        hosts = {"127.0.0.1", "localhost"}
        if config.supervisor.host not in hosts or any(
            a.a2a.host not in hosts or (a.a2a.base_url and (
                a.a2a.base_url.host not in hosts or a.a2a.base_url.scheme != "http"
            )) for a in config.agents.values()
        ):
            raise ValueError("시연 HTTP 주소를 127.0.0.1 또는 localhost로 지정하세요.")
    return config


def main() -> None:
    """Print the effective validated configuration for diagnostics."""

    config = load_config()
    print(json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
