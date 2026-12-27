# CAU 공정 에이전트

## 모델 없이 단독 시연

저장소 최상위 폴더에서 다음 명령을 실행합니다. 첫 번째 명령은 예시를 순서대로 보여 주고 종료합니다. 두 번째는 직접 질문을 입력하는 대화 모드입니다.

```powershell
uv run --frozen python -m cau.demo_agent --example
uv run --frozen python -m cau.demo_agent
```

설치가 끝난 뒤에는 모델, API 키, 외부 DB, Kafka, Unity 없이 계산합니다. 단독 실행은 작업을 전송하지 않습니다. `/reset`으로 대화를 지우고 `/quit`으로 종료합니다.

| 같은 대화에서 순서대로 입력할 문장 | 확인할 결과 |
| --- | --- |
| 사용 가능한 장비를 알려줘 | UNIST 갠트리 시뮬레이터 |
| MRR은 무엇인가요? | 재료 제거율 계산 방법 |
| Ra 0.7 µm 이하에서 생산성을 최대로 해줘 | C 제외, B 선택. Ra 0.65 µm, MRR 144 mm³/min |
| 그 조건 그대로 다시 추천해줘 | Ra 상한을 기억하고 B 선택 |
| 절입 깊이 0.1 mm 이하, 날당 이송량 0.015 mm/날 이하로 바꿔줘 | A만 선택 가능 |
| 조건 초기화 후 생산성 우선 | C 선택. 장비 한계는 유지 |

### 선택 근거와 적용 범위

- AL6061 평면 가공의 **합성 후보 3개**를 비교합니다. 가공 폭 2 mm와 2날 공구를 가정합니다. 날당 이송량은 이송속도 ÷ (회전수 × 날 수)이고, MRR은 이송속도 × 절입 깊이 × 가공 폭입니다. 표면 거칠기 Ra는 가정값입니다.
- 품질 우선은 가장 작은 Ra, 생산성 우선은 가장 큰 MRR을 고릅니다. 균형 모드는 세 후보의 Ra와 MRR을 각 지표의 최악 0, 최선 1로 환산하고 두 점수 중 작은 값이 가장 높은 후보를 고릅니다. 허용 범위를 벗어난 후보는 먼저 제외합니다.
- 장비 검색, 공정 정보 조회, 조건 비교는 각각 로컬 함수로 처리합니다. 그래프 DB, 웹 검색, Dual RSM 예측이나 실측 장비 검증은 수행하지 않습니다. 모의 조건은 트윈 시연 전용입니다.
- 다음 표현의 숫자와 단위를 인식합니다. 단위 생략 시 표의 단위를 사용합니다. 유효한 조건이 하나도 없거나 잘못된 단위를 감지하면 추천을 중단합니다. 자유로운 문장을 모두 해석하지는 못하므로 결과의 **적용 조건**을 확인하세요.

| 입력 예시 | `constraints`의 키 |
| --- | --- |
| Ra 0.7 µm 이하 | `max_ra_um` |
| MRR 100 mm³/min 이상 | `min_mrr_mm3_min` |
| 절입 깊이 0.1 mm 이하 | `max_depth_mm` |
| 날당 이송량 0.015 mm/날 이하 | `max_chip_load_mm_tooth` |
| 이송속도 480 mm/min 이하 | `max_feed_mm_min` |
| 스핀들 12,000 rpm 이하 | `max_spindle_rpm` |

같은 `thread_id`에서는 직전의 선택 기준과 제약을 이어받고 새로 지정한 항목만 변경합니다. 한 요청에 같은 항목을 문장과 숫자로 함께 지정하면 더 엄격한 값을 적용합니다. `조건 초기화` 또는 `constraints.reset_constraints=true`는 사용자 제약과 우선 기준을 초기화합니다. 제약을 만족하지 못한 요청은 저장하지 않습니다. 최근 128개 대화에서 각각 마지막 4회의 메시지를 메모리에 보관합니다.

## AWS Kafka를 사용하는 세 역할 시연

평소에는 `.\demo.cmd`로 같은 PC에서 HTTP를 사용합니다. 현장에서는 [세 PC 실행 안내](../../START_3PC.md)에 따라 site.env에 동일한 브로커 주소를 입력합니다. PC 2는 `.\demo.cmd aws cau`, PC 3은 `.\demo.cmd aws unist`와 Unity 사본 및 작업자 콘솔, PC 1은 점검 후 `.\demo.cmd aws main`을 켭니다.

대시보드에서 **Agent·기능 직접 실행 → 중앙대 → 공정 계획**을 선택합니다. 입력 설정에서 대화 ID를 고정하고 작업 목표에 위 문장을 차례로 입력합니다. 이 모드는 CAU 결과까지만 확인합니다. 장비 조회와 공정 정보는 각각 **설비 선택**, **공정 정보 조회**로 바꿔 실행합니다. `공정조건 → 가공 경로 → UNIST 실행`은 별도 모드이며 트윈을 움직이기 전에 작업자 승인이 필요합니다.

```text
Supervisor → a2a.cau_process.request → CAU 규칙 기반 데모
Supervisor ← a2a.supervisor.reply    ← Plan B 결과를 담은 A2A 응답
```

Plan B는 `thread_id`와 `message`를 받아 대화 및 도구 호출 내역(`messages`), 적용 제약과 제외 사유(`metadata`), 통과한 후보 목록(`table`)을 반환합니다. A2A 응답에서는 해당 결과가 `cau_report`에 포함됩니다. 경로 단계로 전달하는 가공 변수는 회전수와 이송속도입니다.

## 기능과 파일

| 기능(`capability`) | 입력 | 반환 결과 |
| --- | --- | --- |
| `process_planning` | 부품 ID, 선택적 설비 ID·제약 | `process_plan`: 설비와 공정 단계 |
| `equipment_selection` | 부품 ID, 공정 종류·제약 | `equipment_selection`: 후보 설비 |
| `process_information` | 조회 주제 | `process_information`: 지원 기능·공정·소재 |

요청에는 `global_task_id`(전체 작업 연결), `request_id`(개별 요청 식별), `capability`가 들어갑니다. 입력과 결과 형식은 [`contracts.py`](contracts.py)에 정의되어 있습니다.

## 파일을 어디서 보면 되나요?

| 파일 | 역할 |
| --- | --- |
| [`a2a_server.py`](a2a_server.py) | Agent Card, `/health`, A2A HTTP 경로, 서버 실행 |
| [`a2a_executor.py`](a2a_executor.py) | A2A 메시지 해석, 기능별 호출, 결과·오류 상태 반환 |
| [`contracts.py`](contracts.py) | 요청과 결과의 Pydantic 형식 |
| [`backend.py`](backend.py) | 실제 CAU 구현이 맞춰야 할 세 메서드 |
| [`demo_agent.py`](demo_agent.py) | 로컬 대화, 설비·정보 조회, 합성 후보 비교 |
| [`demo_rules.py`](demo_rules.py) | 한국어 수치 조건, 대화 맥락, 장비 한계 |
| [`plan_b.py`](plan_b.py) | 공통 메시지 형식과 후보 검증 |
| [`dummy_backend.py`](dummy_backend.py) | 기존 고정 샘플 YAML |
| [`../../config/fixtures/cau_process_plan.yaml`](../../config/fixtures/cau_process_plan.yaml) | 더미 공정·설비 데이터 |

처음 읽을 때는 `a2a_server.py` → `a2a_executor.py` → `demo_agent.py` 순서가 편합니다.

## 기존 HTTP 샘플 서버 단독 실행

아래 명령은 **저장소 최상위 폴더**에서 실행합니다.

```powershell
uv sync
uv run python -m cau.a2a_server
```

별도 터미널에서 연결을 확인합니다.

```powershell
Invoke-RestMethod http://127.0.0.1:9002/health
Invoke-RestMethod http://127.0.0.1:9002/.well-known/agent-card.json
```

`/health`에 `status: ok`가 나오고 Agent Card에 위 세 기능이 보여야 합니다. Supervisor까지 실행했다면 웹 대시보드에서 **중앙대 Agent**를 선택해 기능을 호출할 수 있습니다. 기본 설정은 [`../../config/agents.yaml`](../../config/agents.yaml)의 `agents.cau_process`입니다.

## 기존 HTTP 방식으로 다른 PC와 협업할 때

CAU PC에는 CAU 서버만 배포하면 됩니다. Windows 배포본 설치, 광고할 IP, 방화벽, Supervisor에서의 주소 등록은 [`../../deployment/cau-process-agent/INSTALL_KO.md`](../../deployment/cau-process-agent/INSTALL_KO.md)를 따르세요. 핵심은 **CAU가 Agent Card에 알리는 `base_url`을 Supervisor PC가 접속 가능한 LAN/VPN 주소로 설정하는 것**입니다. 다른 PC의 `127.0.0.1`은 CAU PC가 아닙니다.

예를 들어 CAU PC가 `192.168.10.20`이면 그 PC에서 서버를 외부 연결이 가능한 주소로 실행하고 Agent Card에 `http://192.168.10.20:9002`를 광고합니다. Supervisor PC의 `CAU_AGENT_URL`도 같은 주소로 설정합니다. 두 PC에서 `/health`와 `/.well-known/agent-card.json`을 확인한 뒤, Supervisor에서는 `--workflow-mode process_then_robot`를 명시해 CAU→SKKU 협업 흐름을 실행합니다. `run_stack`은 로컬 CAU도 함께 켜므로 원격 CAU 구성에는 개별 서버 실행 명령을 사용합니다.

저장소 소스를 CAU PC에 복사해 실행하는 경우의 예시는 다음과 같습니다. 실제 IP로 바꾸고 Supervisor PC에서 CAU PC의 TCP 9002 접속을 허용해야 합니다.

```powershell
# CAU PC: 저장소 최상위 폴더에서
$env:CAU_AGENT_URL = 'http://192.168.10.20:9002'
uv run python -m cau.a2a_server --host 0.0.0.0

# Supervisor PC: 자신의 .env에 같은 URL을 기록하거나 실행 전에 설정
$env:CAU_AGENT_URL = 'http://192.168.10.20:9002'
Invoke-RestMethod http://192.168.10.20:9002/health
```

현재 서버 자체에는 인증·TLS가 없습니다. 원격 연결은 접근을 제한한 사설망/VPN에서 사용합니다.

## 실제 CAU 백엔드로 교체하려면

[`backend.py`](backend.py)의 `CauBackend`가 요구하는 `create_process_plan`, `select_equipment`, `get_process_information`을 실제 CAU 서비스에 맞게 구현합니다. 반환값은 [`contracts.py`](contracts.py)의 Artifact 형식을 따라야 합니다. 그런 다음 [`a2a_server.py`](a2a_server.py)에서 `DummyCauBackend`를 생성하는 부분을 새 백엔드로 바꿉니다.

기존 중앙대 LLM Agent(`thread_id`, `message` → `messages`, `metadata`, `table`)를 그대로 부르려면 새로 구현할 것 없이 `backend.type: llm`으로 바꾸고 `llm.target`에 그 Agent의 주소를 적습니다. 주소 없이 파이썬 함수만 있으면 [`cau_http_server.py`](cau_http_server.py)가 주소를 열어 줍니다. [`llm_adapter.py`](llm_adapter.py)가 답의 표에서 스핀들 회전수와 이송속도를 찾아 `process_plan`으로 바꿉니다. `process_planning`만 지원합니다. 켜는 순서는 [최상위 README](../../README.md)의 **UNIST 방문 통합** 절에 있습니다.

입력 누락은 A2A `input_required`, 지원하지 않는 기능은 거절, 백엔드 오류는 실패로 반환합니다. 더미 결과는 프로세스 메모리에서 `request_id`별로 재사용되며 서버를 다시 켜면 캐시가 사라집니다.

## 관련 문서와 확인

- [Phase 1 CAU 구현 설명](../../docs/phase1_cau_a2a_implementation.md): 계약과 A2A 상태 흐름. 당시 작성한 역사 문서이므로 현재 실행 명령은 이 README를 따릅니다.
- [전체 실행 방법](../../README.md): Supervisor와 다른 기관을 함께 실행할 때.
- 테스트: 저장소 최상위 폴더에서 `uv run python -m unittest discover -s tests -v`.
