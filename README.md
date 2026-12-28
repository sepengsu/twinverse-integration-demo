# Super Agent

## UNIST 갠트리 데모

**기본은 한 PC에서 실행하는 로컬 HTTP입니다.** [설치, 역할별 명령과 시연 순서](START_3PC.md)를 먼저 확인하세요. PowerShell에서 처음 한 번 `.\demo.cmd setup`을 실행합니다.

| 목적 | 실행 명령 | 대시보드와 통신 방식 |
| --- | --- | --- |
| 평소 연습 | `.\demo.cmd` | 로컬 HTTP. 세 기관 모두 127.0.0.1, Kafka와 이벤트 복제 꺼짐 |
| 한 화면에서 실제 Unity 시연 | `.\demo.cmd show`와 새 창에서 `.\demo.cmd show-operator` | [통합 시연](http://127.0.0.1:9010/dashboard/show) 전용 로컬 HTTP, Unity 제어 TCP 9113 |
| 말로 지시해 G-code 만들고 UNIST에 넘기기 | `.\demo.cmd gcode` | [가공 작업실](http://127.0.0.1:9000/dashboard/work). Supervisor가 조건을 추론해 중앙대와 성균관대를 부르고(Kafka), 3D로 보여 줌. 올리기와 스핀들은 사람이 함 ([순서](START_3PC.md#unist-agent에-g-code로-넘기기)) |
| 현장 점검 | 세 PC에서 `.\demo.cmd aws check` | site.env의 KAFKA_BOOTSTRAP_SERVERS에 같은 주소를 넣고 기존 토픽 3개 조회 |
| 기관 실행 | 중앙대 `.\demo.cmd aws cau`, UNIST `.\demo.cmd aws unist` | 각 PC에서 역할 하나씩 실행 |
| Unity 승인 | Unity 사본 Play 후 같은 PC 새 창에서 `.\demo.cmd operator` | 두 모드 모두 TCP/JSON 127.0.0.1:9103, 트윈 전용 |
| 통합 실행 | 메인에서 `.\demo.cmd aws ping` 통과 후 `.\demo.cmd aws main` | 통합 Kafka. 성균관대 경로는 메인의 로컬 HTTP |

[대시보드](http://127.0.0.1:9000/dashboard)에서 입력 설정을 열고 AL6061 시연값을 불러옵니다. 작업 요청 후 UNIST 작업자가 승인합니다. 완료 후 대기점 0개와 0 rpm을 확인합니다. Unity Play와 모든 실행 창을 종료하면 다음 `.\demo.cmd`는 다시 로컬입니다. 설정 파일에 주소가 남아 있어도 기본 실행은 브로커에 접속하지 않습니다.

상태 점검을 기록하려면 `uv run --frozen python -m super_agent.site.check --aws --ping --output check-01.json`을 사용합니다. 실행 중에는 대시보드의 **Kafka 점검 → 점검 기록 저장**을 사용할 수 있습니다. 종료 코드 1은 설정이나 토픽·접속 오류, 2는 기관 응답 누락, 3은 Unity 준비 미확인입니다. 점검은 작업을 제출하지 않습니다.

### 한 PC에서 모의 촬영

Windows에서 Docker Desktop을 Linux 컨테이너 모드로 켜고 저장소 폴더에서 아래 명령을 실행합니다. uv, Chrome 또는 Edge, FFmpeg가 필요합니다. 스크립트가 매번 임시 Kafka를 시작하고 종료할 때 해당 컨테이너를 정리합니다. Edge를 사용하려면 `-Browser msedge`를 덧붙입니다. 결과는 `recordings/visit-날짜-시각`에 저장됩니다. 재촬영 시에도 이전 기록은 유지됩니다.

```powershell
.\tools\visit_lab.ps1 -Full
.\tools\visit_lab.ps1 -Capture
```

#### 시험 전용 브로커를 이미 실행 중인 경우

Python 3.12, uv, Chrome, FFmpeg와 시험 전용 Kafka가 필요합니다. 이 PC에서만 열어 둔 브로커가 `127.0.0.1:29092`를 광고하도록 설정합니다. 리허설은 임시 포트와 세션, `a2a.rehearsal.*` 토픽을 사용합니다. 두 번째 리허설을 동시에 실행하지 않습니다. AWS 주소나 실제 Unity를 사용하지 않습니다.

```powershell
uv run --frozen --with playwright python tools/rehearse_visit.py --output recordings/check-01 --full
uv run --frozen --with playwright python tools/rehearse_visit.py --output recordings/take-01 --capture
uv run --frozen --with playwright python tools/finish_visit.py recordings/take-01
uv run --frozen python tools/build_visit_bundle.py visit-01.zip
```

새 출력 경로를 지정합니다. `--full`은 정상 3회, 거절, 중지, 품질 우선을 점검합니다. `--capture`는 자동 승인을 **모의 실행기에서만** 허용하고 두 창을 30초 동안 동시에 캡처합니다. 출력은 1920×1080, 30 fps, 무음입니다. 실제 캡처 빈도는 PC 성능에 따라 달라집니다. 편집본은 30초 녹화 구간 안에서 두 화면을 전환하므로 승인과 복귀가 다 담겼는지 확인하세요. 배포 ZIP에서 실제 환경 설정, 인증 정보, 실행 기록, 영상과 Unity 프로젝트는 제외합니다.

기관별 에이전트를 A2A로 조정하고, 각 에이전트가 독립 MCP 서버에 연결하도록 구성하는 프로젝트입니다.

현재 구현된 범위는 Phase 1, Phase 2, Phase 3입니다.

- CAU Dummy Agent: `process_planning`, `equipment_selection`, `process_information`
- SKKU Robot Agent: `robot_path_planning`, `robot_state_query`, `path_validation`
- Supervisor Agent: `manufacturing_pilot_workflow`
- 통신: 공식 A2A SDK REST transport
- 기본 포트: Supervisor `9000`
- 기본 포트: CAU `9002`
- 기본 포트: SKKU `9001`
- SKKU Agent는 Twinverse FastMCP `http://127.0.0.1:8000/mcp`를 감싸며, Phase 2에서는 plan-only 동작만 허용합니다.

## 소스 구조

```text
src/
  agent_shared/             # 공유 설정·A2A 형식
  cau/                      # CAU 공정 A2A Agent
  skku/                     # 기존 SKKU 로봇 A2A Agent
  unist/                    # UNIST A2A Agent (작업자 승인, Unity 실행)
    controller.py            # UNIST 작업 원점, 도달 검사, 승인, 구간 실행과 결과 처리
    unity_tcp.py             # 같은 PC에서만 TCP/JSON 연결 수락
    unity/GantryTcpClient.cs # 기존 갠트리 공개 함수를 호출하는 Unity 클라이언트
    unity/A2APathPreview.cs  # Twinverse 장면 로컬 시연용
  super_agent/
    site/                   # PC 역할별 실행
    supervisor/             # Supervisor 실행·A2A·대시보드
      workflow.py            # 요청·작업 순서·상태 저장
      requests.py            # Agent 요청 생성·CAU→SKKU 변환
      registry.py            # 기능별 Agent 주소 선택
  ui/                       # Supervisor가 제공하는 웹 대시보드
```

UNIST A2A Agent와 기관 간 Kafka 통신은 `config/unist_visit.yaml`에서만 켜집니다. 아래 **UNIST 방문 통합** 절을 보세요. 기본 설정 `config/agents.yaml`의 시연은 그대로입니다.

Supervisor의 핵심 흐름은 `app.py`(서버 구성) → `executor.py`(실행) → `workflow.py`(상태)입니다. 기관별 요청 형식은 `requests.py`, Agent 주소 선택은 `registry.py`에서 확인할 수 있습니다.

기관·역할별로 처음 읽을 문서: [CAU](src/cau/README.md) · [SKKU](src/skku/README.md) · [UNIST Unity](src/unist/README.md) · [Supervisor](src/super_agent/README.md). 각 문서에 담당 코드, 실행, PC 분리 범위와 확인 방법을 적었습니다.

기관별 README는 단독으로도 핵심 실행 방법을 읽을 수 있습니다. `docs/`와 `deployment/`는 현재 `.gitignore` 대상이므로 저장소를 Git으로 전달할 때 해당 폴더의 상세 문서까지 필요하면 별도로 포함해야 합니다.

Python 서비스는 각각 `python -m cau.a2a_server`, `python -m skku.app`, `python -m super_agent.supervisor`로 실행합니다. `agent_shared`는 공통 모듈이며 서버가 아닙니다. UNIST Agent는 `python -m unist.agent_adapter --config config/unist_visit.yaml`로 실행합니다.

타기관 PC에 `tools/` 전체를 복사할 필요는 없습니다. CAU에는 `deployment/cau-process-agent`에서 만든 배포 ZIP만 전달하면 됩니다. 현재 Twinverse 시연 환경을 그대로 재현할 때만 `tools/run_twinverse_http.py`와 `tools/twinverse_anchor_patch.py`를 함께 사용합니다. 그 밖의 `tools`는 이 PC의 빌드·촬영·검증 보조 파일입니다.

## 설정

기본 설정은 `config/agents.yaml`에서 읽습니다. 값은 다음 우선순위로 병합됩니다.

1. 운영체제 환경변수
2. `.env`
3. YAML
4. 코드 기본값

```powershell
Copy-Item .env.example .env
uv run python -m agent_shared.config
```

다른 YAML이나 `.env` 파일을 사용할 수도 있습니다.

```powershell
$env:SUPER_AGENT_CONFIG_FILE = "config/production.yaml"
$env:SUPER_AGENT_ENV_FILE = ".env.production"
uv run python -m agent_shared.config
```

환경변수는 `SUPER_AGENT_` 접두사와 `__` 중첩 구분자를 지원합니다.

```text
SUPER_AGENT_SUPERVISOR__PORT=9100
SUPER_AGENT_AGENTS__SKKU_ROBOT__MCP__URL=http://127.0.0.1:8000/mcp
SUPER_AGENT_AGENTS__CAU_PROCESS__ENABLED=true
```

자주 사용하는 주소에는 짧은 별칭도 사용할 수 있습니다.

```text
SKKU_AGENT_URL=http://127.0.0.1:9001
TWINVERSE_MCP_URL=http://127.0.0.1:8000/mcp
CAU_AGENT_URL=http://127.0.0.1:9002
```

Twinverse MCP Client Agent와 같은 supervisor LLM 환경변수도 지원합니다.

```text
SUPERVISOR_AGENT_MODEL="openrouter:anthropic/claude-sonnet-5.6"
SUPERVISOR_AGENT_KWARGS='{"reasoning_effort":"low"}'
```

실제 LLM-backed planner/client를 켤 때 provider key는 로컬 `.env` 또는 OS 환경변수에만 둡니다.

```text
OPENROUTER_API_KEY=...
OPENAI_API_KEY=...
```

Twinverse의 MQTT, Kafka, Unity 설정과 인증정보는 Twinverse 프로젝트에서 관리하고, 이 프로젝트에는 MCP 주소만 전달하는 구성을 권장합니다.

## CAU Dummy A2A 서버 실행

```powershell
uv sync
uv run python -m cau.a2a_server
```

기본 서버 주소는 `http://127.0.0.1:9002`이며 Agent Card는 `http://127.0.0.1:9002/.well-known/agent-card.json`에서 확인할 수 있습니다.

## SKKU Robot A2A 서버 실행

Twinverse FastMCP 서버를 먼저 실행합니다.

```powershell
cd ..\twinverse
uv run --package twinverse-mcp-server twinverse-mcp-server http
```

그 다음 이 프로젝트에서 SKKU A2A Agent를 실행합니다.

```powershell
uv run python -m skku.app
```

기본 서버 주소는 `http://127.0.0.1:9001`이며 Agent Card는 `http://127.0.0.1:9001/.well-known/agent-card.json`에서 확인할 수 있습니다.

Phase 2의 SKKU Agent는 `plan_only`만 지원합니다. `start_path`, `real_start`, `move_tcp*`, 물리 robot motion, gripper actuation은 자동 호출하지 않습니다.

## Supervisor 실행

CAU Agent, SKKU Agent가 떠 있는 상태에서 Supervisor를 실행합니다.

```powershell
uv run python -m super_agent.supervisor.app
```

기본 서버 주소는 `http://127.0.0.1:9000`입니다.

브라우저에서 `http://127.0.0.1:9000/dashboard`를 열면 에이전트 연결 상태, 작업 실행, 실제 A2A 요청·응답 타임라인, JSON 상세와 결과물을 확인할 수 있습니다. 실행 중인 작업도 실시간으로 갱신되며 통신 기록을 JSON으로 내보낼 수 있습니다. 사용법은 `docs/dashboard.md`에 있습니다.

대시보드의 **Unity에서 경로 확인·재생**을 선택하면 공정 계획과 경로 발행 이후 Unity의 작업별 명령 승인과 로컬 재생 완료까지 기다립니다. 출발·상승·접근·도착 네 타깃을 만들며, 이번 작업의 명령 ID 5개와 실제 타깃 수 4개를 대조합니다. 관절 해석이 가능하면 Unity의 타깃 로봇을 로컬에서 재생하고, 불가능하면 TCP 경로 표시로 구분합니다. 충돌 검사 기능은 아직 없으므로 결과의 `collision_free`는 `null`, `collision_check`는 `not_performed`입니다. 설치와 시연 절차는 `docs/dashboard.md`의 Unity 절을 참고하세요.

REST entry point:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri http://127.0.0.1:9000/workflow `
  -ContentType "application/json" `
  -Body '{
    "global_task_id": "TASK-001",
    "goal": "Plan a robot path directly.",
    "part_id": "skku/workpiece_01",
    "source": "skku/workpiece_01",
    "destination": "skku/work_table_01"
  }'
```

Supervisor 자체도 A2A Agent로 동작하며, Agent Card는 `http://127.0.0.1:9000/.well-known/agent-card.json`에서 확인할 수 있습니다.

Phase 3 상세 문서는 `docs/phase3_supervisor_integration.md`에 있습니다.

## UNIST 방문 통합

세 기관의 프로그램을 차례로 불러 한 작업으로 잇습니다. 중앙대가 **얼마나 빠르게**, 성균관대가 **어떤 길로**를 정하고, UNIST가 사람의 승인을 받아 움직입니다.

UNIST에서는 **외부 Python 에이전트**가 작업을 관리합니다. Unity와의 통신은 같은 PC의 `127.0.0.1:9103`에서 TCP/JSON으로 처리합니다. [실행 방법과 함수별 매개변수](src/unist/README.md)를 참고하세요.

### 중앙대 데모로 먼저 확인하기

**LLM 없이 중앙대만 시험**하려면 `uv run --frozen python -m cau.demo_agent --example`을 실행합니다. 직접 대화하려면 `--example`을 생략합니다. [입력 예시와 지원 제약](src/cau/README.md)에서 조건 유지와 초기화 방법을 확인할 수 있습니다. AWS Kafka 연동은 위의 세 역할 설정을 유지하세요.

`--demo`는 중앙대의 Plan B 형식을 로컬에서 재현합니다. 중앙대 LLM, 연구용 DB, Unity 프로젝트 없이 **합성 AL6061 시편**의 후보와 선택 근거를 확인할 수 있습니다. 고정값 연습은 기존 `--practice`, 실제 중앙대 연결은 아래 연구용 혼합 구성을 참고합니다.

저장소 폴더의 PowerShell 창 두 개에서 아래 명령을 각각 실행합니다. 로컬 시험 중에는 `UNIST_TRANSPORT=http`와 장비 실행 차단을 유지합니다.

```powershell
# 첫 번째 창
$env:UNIST_TRANSPORT = "http"
$env:UNIST_UNITY_TRANSPORT = "tcp"
$env:UNIST_ALLOW_MACHINE_RUN = "false"
uv run --frozen python -m super_agent.site.run main --demo

# 두 번째 창
uv run --frozen python -m unist.fake_tcp --auto-approve --speed 10
```

[대시보드](http://127.0.0.1:9000/dashboard)에서 공정조건 → 경로 → UNIST 실행을 고릅니다. 재질은 `AL6061`, 실행 방식은 **트윈에서만 실행**으로 둡니다. 실행 후 합성 데이터 항목을 펼치면 후보표가 보입니다. 두 창은 각각 Ctrl+C로 종료합니다.

| 선택 기준 | `constraints.objective` | 선택 규칙 | 기본 장비 한계에서 선택한 후보 |
| --- | --- | --- | --- |
| 품질 우선 | `quality` | 표면 거칠기 Ra 최소 | A · 12,000 rpm · 360 mm/min |
| 균형 | `balanced` | Ra와 MRR의 개선도를 각각 0~1로 환산해 두 값 중 작은 쪽을 최대화 | B · 12,000 rpm · 480 mm/min |
| 생산성 우선 | `productivity` | 재료 제거율 MRR 최대 | C · 10,000 rpm · 600 mm/min |

- 기관 간 Supervisor가 작업별 `global_task_id`를 관리합니다. 대화 ID인 `thread_id`를 지정하면 같은 대화에서 이전 재질과 선택 기준을 이어 쓸 수 있습니다. 비워 두면 작업 ID를 사용합니다. 메모리에 대화 128개, 대화당 최근 4회만 보관합니다.
- 중앙대 내부에서 장비 검색 → 공정 정보 조회 → 조건 최적화 순으로 처리합니다. 직접 실행 기능은 `equipment_selection`, `process_information`, `process_planning`입니다. 작업 결과의 `artifacts.process_plan.cau_report`에 도구 호출과 응답(`messages`), 선택 근거(`metadata`), 후보표(`table`)가 남습니다.
- Ra 상한, MRR 하한, 절입 깊이·날당 이송량·회전수·이송속도 상한을 먼저 적용합니다. 같은 대화에서는 수치 조건이 유지됩니다. 일치하는 후보가 없거나 합성 조건으로 장비 실행을 요청하면 경로 생성 전에 중단합니다. 선택한 회전수와 이송속도만 경로에 반영합니다. 절입 깊이는 후보 비교용이고 Ra는 가정값입니다.
- PC를 분리할 때는 [현장 실행 순서](START_3PC.md)에 따라 `.\demo.cmd aws cau`, `.\demo.cmd aws unist`, `.\demo.cmd aws main`으로 실행합니다. `main`과 `main --demo`는 세 기관 모두 로컬 HTTP를 사용합니다.

Plan B만 확인하려면 별도 창에서 `uv run --frozen python -m cau.cau_http_server cau.demo_agent:ask`를 실행합니다. 요청 예시는 아래와 같습니다.

```powershell
$body = @{thread_id="cau-01"; message="AL6061 시편을 품질 우선으로 가공할 조건을 추천해 주세요."} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8100 -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

### 핵심 흐름

| 순서 | 하는 일 | 코드 |
| --- | --- | --- |
| 1 | 대시보드에서 **작업 실행**을 누르면 중앙대에 재질과 장비 한계를 보내 회전수와 이송속도를 묻습니다. | `src/cau/demo_agent.py`, 연구용 `src/cau/llm_adapter.py` |
| 2 | 답의 표에서 두 값을 읽습니다. UNIST 상한을 넘으면 상한으로 낮추고 그 사실을 결과에 적습니다. | `src/super_agent/supervisor/requests.py`의 `machining_conditions` |
| 3 | 성균관대가 그 속도로 평면을 왕복하는 경로를 만듭니다. | `src/skku/surface_path.py` |
| 4 | UNIST 에이전트가 범위와 도달 여부를 검사하고 작업자 승인 후 구간별 명령을 전달합니다. | `src/unist/agent_adapter.py`, `controller.py`, `unity_tcp.py`, `unity/GantryTcpClient.cs` |

이 순서대로 부르는 코드는 `src/super_agent/supervisor/executor.py`입니다. **답이 없으면 그 자리에서 멈추고 이유를 보여 줍니다. 다른 값으로 대신하지 않습니다.**

### Python에서 직접 실행하기

`uv run --frozen python -m super_agent.site.run main`과 `main --demo`는 로컬 HTTP로 실행됩니다. `main --practice`는 연습용 고정값을 씁니다. `cau --aws`, `unist --aws`, `main --aws`는 통합 시연에 해당합니다. 기본 시연은 중앙대 합성 데이터와 UNIST TCP 트윈을 사용합니다. 공통 실행기는 각 프로세스에 전송 방식을 전달하므로 기존 환경 변수와 충돌하지 않습니다.

### 연구용 혼합 구성과 중앙대 LLM

현장 데모와 별개로 기존 연구용 백엔드와 혼합 구성이 필요할 때만 `--aws --configured`를 함께 지정합니다. 이 고급 모드는 YAML과 site.env의 설정을 그대로 사용합니다. 중앙대만 원격으로 연결하는 경우 양쪽에 같은 브로커와 `CAU_BACKEND=llm`, `CAU_TRANSPORT=kafka`, `UNIST_TRANSPORT=http`를 지정합니다. 실제 중앙대 프로그램이 필요합니다.

```powershell
# 중앙대 PC에서 기존 Python으로 서버를 켠 뒤 별도 창에서 역할 실행
python src/cau/cau_http_server.py 모듈이름:함수이름 --folder 중앙대_프로그램_폴더
uv run --frozen python -m super_agent.site.run cau --aws --configured
# 메인 PC
uv run --frozen python -m super_agent.site.run main --aws --configured
```

### 연구용 혼합 구성에서 고칠 곳

고친 뒤에는 그 PC의 창에서 Ctrl+C로 끄고 다시 켭니다.

| 이럴 때 | 고칠 곳 |
| --- | --- |
| "회전수와 이송속도를 찾지 못했습니다. 받은 열: …" | `src/cau/llm_adapter.py`의 `NAMES`에 그 열 이름을 더합니다. |
| 중앙대에 묻는 말을 바꾸고 싶다 | `src/cau/llm_adapter.py`의 `build_message` |
| 중앙대 프로그램이 다른 주소에 있다 | `site.env`의 `CAU_LLM_TARGET` |
| 중앙대 프로그램을 메인 PC에서 켠다 | 메인 PC `site.env`에 `CAU_TRANSPORT=http` |
| UNIST PC가 메인 PC와 따로 있다 | 메인 PC `site.env`에 `UNIST_TRANSPORT=kafka`. UNIST PC에서는 `uv run python -m super_agent.site.run unist --aws --configured` |
| 작업 범위나 속도 상한이 다르다 | `config/unist_visit.yaml`의 `limits` |
| 다른 경로를 쓰고 싶다 | 메인 PC `site.env`의 `SKKU_PATH_FILE`(x,y,z mm 세 열) 또는 `src/skku/surface_path.py` |
| 포트가 이미 쓰이고 있다 | 기관의 A2A 주소는 설정 파일에서 변경합니다. Unity의 로컬 TCP 포트는 에이전트와 Unity 양쪽의 `UNIST_UNITY_TCP_PORT`로 맞춥니다. |
| 중앙대 프로그램 없이 PC끼리 이어지는지만 보고 싶다 | 세 PC의 `demo.cmd aws` 시연 절차를 사용합니다. |

TCP 모드는 Unity 시뮬레이션 전용입니다. 실제 장비 실행 요청은 거절합니다.

끝난 작업의 통신 기록과 결과는 `logs/runs`에 작업마다 JSON 파일로 남습니다. AWS 서버를 거치는 시험은 `KAFKA_TEST_BOOTSTRAP=주소:포트`로 **시험용** Kafka를 지정했을 때만 돕니다.

## 전체 local stack 실행

개별 서버를 따로 켜지 않고 Phase 3 stack을 한 번에 구동하려면 다음을 사용합니다.

```powershell
uv run python -m super_agent.supervisor.run_stack
```

실제 Twinverse FastMCP까지 함께 띄우려면 sibling `..\twinverse` repo가 있는 상태에서 다음을 사용합니다.

```powershell
uv run python -m super_agent.supervisor.run_stack --start-twinverse
```

실행 중인 Supervisor에 workflow를 보내려면 별도 터미널에서 다음을 실행합니다.

```powershell
uv run python -m super_agent.supervisor.send_workflow --global-task-id TASK-001 --pretty
```

전체 stack 실행과 sample workflow 요청을 한 번에 수행할 수도 있습니다.

```powershell
uv run python -m super_agent.supervisor.run_stack --start-twinverse --run-sample
```

테스트:

```powershell
uv run python -m unittest discover -s tests -v
```

## 실행 방식 선택

기본값은 `workflow_mode: "direct"`입니다. 대시보드에서 등록된 Agent와 기능을 선택하면 해당 기능을 단독 실행합니다. 공정 계획이나 CAU 접속은 로봇 경로 직접 실행의 선행 조건이 아닙니다. 로봇 경로의 처음 선택된 Agent는 SKKU이며, 다른 기능으로 바꿀 수 있습니다.

API는 `capability`(기본 `robot_path_planning`), 선택적 `agent_id`, 기능별 `input` JSON을 지원합니다. 로봇 기능의 `input`은 `RobotTaskInput`, CAU 기능은 해당 요청 모델의 업무 필드입니다. 그 외 등록된 기능의 `input`은 A2A 요청 본문으로 전달하며, 스키마·작업 ID·기능 필드는 Supervisor가 설정합니다. 기관의 실제 입력 규격에 맞게 값을 제공해야 합니다. 결과는 Agent가 반환한 Artifact 이름으로 저장합니다. 같은 기능을 여러 기관이 제공하면 `agent_id`로 지정합니다.

기존 공정 계획 → 로봇 경로 방식은 `workflow_mode: "process_then_robot"`를 명시하면 사용할 수 있습니다. 대시보드의 실행 방식 선택에도 남아 있습니다. Unity 승인·재생은 로봇 경로 계획에서만 선택 가능하며, 로봇 요청은 두 모드 모두 `plan_only`로 유지합니다.

```powershell
# 직접 로봇 경로 실행 (기본)
uv run python -m super_agent.supervisor.send_workflow --agent-id skku_robot --pretty

# 중앙대 정보 조회만 실행
uv run python -m super_agent.supervisor.send_workflow --capability process_information --agent-id cau_process --pretty

# 기존 기관 협업 순서 선택
uv run python -m super_agent.supervisor.send_workflow --workflow-mode process_then_robot --source skku/workpiece_01 --requested-machine-id skku/work_table_01 --pretty
```
