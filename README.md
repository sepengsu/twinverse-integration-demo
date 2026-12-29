# Twinverse 통합 데모

`unist-gcode`는 `jaewon-integration`에 UNIST에서 실제로 깎은 방식의 G-code와, 그 G-code를 UNIST에 보내는 마지막 단계를 더한 브랜치입니다. AWS 모드에서는 **메인 PC가 Supervisor, Client, 대시보드를 제공**하고, CAU, SKKU, UNIST가 각각 다른 PC에서 같은 AWS Kafka 브로커로 A2A 메시지를 주고받습니다.

| 담당 | 통신과 역할 | 안내 |
| --- | --- | --- |
| 메인 PC | 대화를 관리하고 세 기관에 요청을 보내 결과를 검토합니다. | [실행 방법](#통합-대시보드-시작) · [체크리스트](#업데이트-체크리스트) |
| 중앙대 | Kafka에서 `process_planning` 요청을 받아 기존 Supervisor의 추가 질문 또는 확정 조건을 돌려줍니다. | [CAU Wiki](https://github.com/sepengsu/twinverse-integration-demo/wiki/CAU-Integration) · [저장소 문서](wiki/CAU-Integration.md) |
| 성균관대 | Supervisor의 부탁을 읽고 홈의 배치를 정해 `slot_milling`의 G-code를 만듭니다. 6단계 시나리오에서는 `surface_path_planning`의 경로점을 반환합니다. | [SKKU 저장소](https://github.com/sepengsu/skku-alchemist-gcode-generator) · [SKKU Wiki](https://github.com/sepengsu/twinverse-integration-demo/wiki/SKKU-Integration) · [저장소 문서](wiki/SKKU-Integration.md) |
| UNIST | 부탁의 말과 G-code 파일을 A2A 메시지 하나(`gcode_machining`)로 받아 가공하고 답합니다. 6단계 시나리오에서는 `task_execution` 요청의 경로점을 받아 작업자 승인 후 Unity 시뮬레이션 결과를 돌려줍니다. | [G-code 받는 방법](unist/README.md) · [UNIST Wiki](https://github.com/sepengsu/twinverse-integration-demo/wiki/UNIST-Integration) · [저장소 문서](wiki/UNIST-Integration.md) |

**G-code를 어디까지 전달하나요?** 작업실에서 “UNIST에 보내 줘”라고 하면 보낼 말과 파일이 확인 창에 뜨고, 누르면 UNIST Agent에 갑니다. UNIST의 답은 대화에 그대로 나옵니다. 장비를 언제 움직일지는 UNIST 현장에서 정합니다. 6단계 시나리오에서 UNIST로 전송하는 데이터는 표면 경로점 `targets[]`입니다.

## 업데이트 체크리스트

체크한 항목은 이 브랜치에 구현된 기능입니다. 현장 PC에서 확인할 항목과 후속 개발은 따로 표시했습니다.

### 구현 완료

- [x] **대화** — 텍스트·음성 입력, 채팅 이력, 통신 중인 에이전트 강조, 프로젝트에 저장한 [Supervisor 및 기관 아이콘](src/ui/icon/README.md).
- [x] **중앙대** — 기존 구조화 응답과 일반 문자열을 지원합니다. 메인 Supervisor LLM이 원문과 대화를 읽고, 모호한 조건을 확인하는 동안 SKKU 호출을 보류합니다.
- [x] **SKKU** — 독립 저장소에서 실행하는 Kafka 워커, 부탁의 말을 읽고 홈의 배치를 정하는 LLM, 공정조건과 `step_down_mm`을 반영한 슬롯 경로 생성, 시험용·가공용 G-code 분리.
- [x] **3D 미리보기** — [UNIST 갠트리 모델](src/ui/models/README.md)로 G-code 재생, 전체·로봇·가공·위·옆 시점 지원.
- [x] **UNIST에 보내기** — 대화에서 시키고 확인 창에서 누르면 부탁의 말과 시험용 또는 가공용 G-code를 메시지 하나로 전송, 진행 상황과 답을 대화에 표시, 가공용이면 회전수 대조, 공구·스핀들·바이스 확인 사항을 파일 안에도 기재.
- [x] **UNIST 요청** — 6단계 시나리오의 최종 경로를 `task_execution`으로 전달하고 `task_result` 수신.

### 현장 점검

- [ ] **공통** — 네 PC의 브로커 설정을 맞추고 각 기관 워커를 하나씩 시작합니다. 메인 PC에서 `aws check`와 `aws ping`으로 토픽, `round_trip`, `unity_ready`를 확인합니다.
- [ ] **중앙대** — 실제 Supervisor가 추가 질문을 한 뒤 앞선 입력을 유지하는지 확인합니다. 최종 회전수·이송속도·회당 절입을 대시보드의 **가공 조건**과 대조합니다.
- [ ] **SKKU** — 사용자 지정값과 상한 적용 여부를 확인하고, 최종 절입 깊이를 생성된 G-code의 Z 단계와 비교합니다.
- [ ] **UNIST 시나리오** — Unity에서 승인·거절을 각각 시험하고 경로의 `path_id`가 요청과 결과에서 같은지 확인합니다.
- [ ] **UNIST에 보내기** — UNIST가 [안내](unist/README.md)대로 받는 프로그램을 켜면 연결 상태에 UNIST가 연결됨으로 나옵니다. 시험용을 먼저 보내 공구가 판에 닿지 않고 지나가는지 확인한 뒤 가공용을 보냅니다.

### 후속 개발

- [ ] “공구가 5번 왕복하는 이유가 뭐야?” 같은 설명 요청에서 횟수를 공구 지름으로 해석하지 않도록 구분합니다.

## 통합 대시보드 시작

Git, Python 3.12와 uv를 준비하고 PowerShell에서 저장소 루트를 엽니다. **메인 PC만으로 확인**하려면 `.\demo.cmd setup` 이후 `.\demo.cmd local`을 실행하고 슬롯 예시를 선택하세요. **네 PC를 AWS Kafka로 연결**할 때는 아래 순서로 진행합니다.

1. PowerShell에서 `.\demo.cmd setup`을 실행하고 생성된 `site.env`의 `KAFKA_BOOTSTRAP_SERVERS`에 공통 브로커의 `호스트:포트`를, `UNIST_TOKEN`에 UNIST와 나눠 가질 토큰을 입력합니다. 토큰은 양쪽이 같으면 되고 `[guid]::NewGuid().ToString("N")`으로 만들 수 있습니다. 중앙대가 문자열을 반환하면 [메인 Supervisor LLM 설정](#메인-supervisor-llm-설정)도 적용합니다.
2. CAU, [SKKU](https://github.com/sepengsu/skku-alchemist-gcode-generator), UNIST PC에서 받는 프로그램을 하나씩 실행합니다. UNIST는 [G-code 받는 방법](unist/README.md)을 따르고, 6단계 시나리오를 할 때만 [Unity 워커](wiki/UNIST-Integration.md)로 바꿔 켭니다. 성균관대는 별도 저장소에서 `.\demo.cmd setup` 후 `site.env`를 설정하고 `.\demo.cmd aws skku`를 실행합니다. 요청 토픽은 `a2a.cau_process.request`, `a2a.skku_path.request`, `a2a.unist_task.request`입니다. 공통 응답 토픽은 `a2a.supervisor.reply`입니다.
3. `.\demo.cmd aws check`로 브로커와 네 토픽을 확인합니다. 작업실만 쓸 때는 대시보드 톱니바퀴의 연결 상태로 중앙대, 성균관대, UNIST가 연결됐는지 봅니다. `.\demo.cmd aws ping`은 6단계 시나리오용이며 `round_trip`은 세 워커의 응답 여부입니다. `unity_ready`는 UNIST가 보고한 트윈의 연결과 대기 상태입니다. CAU의 내부 구현은 검사하지 않습니다.
4. `.\demo.cmd aws main`을 실행하면 [통합 대시보드](http://127.0.0.1:9000/dashboard)가 열립니다. 대화 방식은 서버에서 정합니다.

## 서버에서 대화 방식 지정

AWS에서는 `site.env`, 로컬에서는 `.env`에 다음 중 한 줄을 넣고 Supervisor를 다시 시작합니다. 운영체제 환경 변수가 파일보다 우선합니다.

| 설정 | 동작 |
| --- | --- |
| `SUPERVISOR_MODE=autonomous` | 기본값. 자연어로 슬롯 계획을 만들고 3D, 가공 조건, G-code를 검토합니다. |
| `SUPERVISOR_MODE=scenario` | CAU 3단계 → SKKU 2단계 → UNIST 1단계 순으로 진행합니다. CAU가 추가 질문을 하면 같은 단계에서 답합니다. 원격 워커가 필요합니다. |

서버는 선택한 대화 API만 제공합니다. 브라우저에서 주소나 저장된 설정을 바꿔도 대화 방식은 바뀌지 않습니다. 이 설정은 기관별 HTTP와 Kafka 연결 방식을 변경하지 않습니다.

## 시연 순서

메인 PC에서 `.\demo.cmd aws main`을 켜고, 톱니바퀴의 연결 상태에서 중앙대와 UNIST가 연결됐는지 먼저 봅니다.

| 순서 | 말하거나 할 일 | 화면에 나오는 것 |
| --- | --- | --- |
| 1. 중앙대 | “깊이 0.1 mm로 슬롯을 만들고 싶어요. 가공 조건을 확인해 주세요.” | 중앙대가 재질과 공구 지름을 되물음 |
| 2. 중앙대 | “재질은 AL6061이고 2 mm 엔드밀을 사용해요.” (UNIST에 실제로 꽂힌 공구로 말합니다) | 추천받은 회전수와 이송속도, 이 조건으로 할지와 슬롯 개수, 가공 경로를 묻는 말 |
| 3. 성균관대 | “네, 그 조건으로 해 주세요. 슬롯은 3개, 좌우로 파 주세요.” | 판을 가로지르는 슬롯의 3D 미리보기, G-code, 검토 완료 |
| 4. UNIST | “시험용을 UNIST에 보내 줘” → 확인 창에서 **보내기** | 말과 파일이 함께 가고 UNIST가 답함. 판보다 10 mm 위로 지나가는 파일입니다 |
| 5. UNIST | 시험용이 문제없이 끝난 뒤 “이제 실제로 깎아 달라고 해 줘” → **보내기** | 스핀들을 켜고 가공한 뒤 끄라는 말과 가공용 파일이 감 |

실제로 깎은 때와 같은 홈 3개, 깊이 0.1 mm는 약 2분 걸립니다. 깊게 파면 나눠 깎는 횟수만큼 길어집니다. UNIST 작업자가 공구, 시편, 바이스를 보고 펜던트의 원격 키를 켜 둔 동안에만 장비가 움직입니다. 보내기 전에 작업자와 맞추고, 현장에 사람이 있을 때만 보내세요. 스핀들은 G-code로 켜고 끌 수 없어 말로 부탁합니다. G-code는 2026-12-29에 UNIST에서 실제로 깎은 방식과 같습니다. X는 갠트리(M62), Y는 로봇팔(M60), 높이는 갠트리가 움직입니다. 공구가 판 좌우 10 mm 밖까지 홈 깊이로 지나가니 바이스 턱이 그보다 낮은지 확인하세요.

## 6단계 시나리오

**한 번 전송할 때 한 기관만 호출합니다.** 음성 입력은 한국어 인식 결과를 글로 채웁니다. 글을 수정하고 보내기 버튼이나 Enter를 누르세요. Shift+Enter로 줄을 바꿉니다. 브라우저에 따라 음성 인식 서비스로 음성이 전송될 수 있으며 지원되지 않는 환경에서는 텍스트로 진행할 수 있습니다.

| 순서 | 기관 | 입력 예시 | 다음 단계에 사용하는 결과 |
| --- | --- | --- | --- |
| 1 | CAU | AL6061 가공 조건을 추천해 줘 | 조건 제안 |
| 2 | CAU | 표면 거칠기 Ra 0.7 µm 이하로 조정해 줘 | 같은 대화에서 조건 조정 |
| 3 | CAU | 위 제약을 만족하는 최종 조건을 골라 줘 | 이송 속도 및 스핀들 회전수 |
| 4 | SKKU | 줄 간격 5 mm로 계산해 줘 | 경로 미리보기 |
| 5 | SKKU | 간격을 3 mm로 바꿔 줘 | 최종 경로 |
| 6 | UNIST | 최종 경로를 트윈에서 실행해 줘 | 작업자 승인 후 시뮬레이션 결과 |

CAU 요청은 공통 `thread_id`를 사용합니다. 세 번째 단계에서는 한 후보의 회전수와 이송속도가 필요합니다. 구조화된 조건이 없으면 Supervisor LLM이 원문을 읽습니다. 값이 불명확하면 같은 단계에서 다시 묻고 다음 답변을 중앙대에 전달합니다.

SKKU는 화면에 보이는 줄 간격과 접근 높이를 사용합니다. 예시처럼 숫자와 mm 단위를 입력하면 해당 칸에 반영되며 보내기 전에 직접 조정할 수 있습니다. 기본 시편은 `specimen_01`이고 가공 영역은 `config/unist_visit.yaml`의 설정을 따릅니다. 마지막 요청은 `unity_simulation`으로 고정됩니다.

실패 또는 취소 시 같은 단계에 머무릅니다. 새로고침해도 같은 탭에서 대화가 이어집니다. 서버가 재시작되거나 오래된 세션이 정리되면 새 대화로 시작합니다. 여섯 단계가 끝나면 **새 대화**로 다시 시작하세요.

브로커 없이 호출 순서와 실패 처리를 시험하려면 `.\.venv\Scripts\python.exe -m unittest tests.test_client`를 실행합니다.

## 자율 작업실

`SUPERVISOR_MODE=autonomous`에서 작업 대화에 자연어로 슬롯 계획을 입력합니다.

- AWS 모드에서 “6 mm 엔드밀로 슬롯 3개, 깊이 1 mm”를 보내면 CAU에 공정조건을 묻고 SKKU에 슬롯 가공 계획을 요청합니다. CAU가 추가 질문을 하면 같은 대화에서 답합니다. 공구 지름을 사용자와 CAU 모두 지정하지 않으면 입력을 요청합니다.
- 로컬에서는 외부 워커 연결이 없어도 화면의 예시를 눌러 SKKU 계획을 확인할 수 있습니다. 공구 지름, 회전수, 이송속도를 포함하세요. 화면 예시는 소프트웨어 테스트에 쓰는 값입니다.
- **3D 미리보기**는 브라우저에서 생성된 G-code를 읽어 갠트리 로봇, 판재와 공구 경로를 그립니다. 마우스로 회전·확대하고 치수와 도달 범위 표시를 전환할 수 있습니다. 이 화면은 UNIST Unity나 실장비와 실시간으로 동기화되지 않습니다.
- **가공 조건**은 각 수치의 출처와 상한 적용 내역을 보여 줍니다. **통신 기록**에서 실행별 A2A 데이터를 확인하세요.
- **G-code**에서 시험용과 가공용 파일을 구분해 검토하고 저장합니다. 작업실은 판재 모서리를 기준으로 슬롯을 계산합니다. 6단계의 작업 원점과 경로점 검증은 별도로 유지됩니다.
- **UNIST에 보내기**는 대화에서 시키거나 **G-code**의 버튼을 누릅니다. 보낼 말과 파일이 확인 창에 뜨고, 사용자가 눌러야 나갑니다. 검토를 통과한 결과만 보낼 수 있고 연습용 조건은 보낼 수 없습니다. 메시지에는 `UNIST_TOKEN`으로 만든 서명이 붙고, UNIST는 서명이 맞는 것만 받습니다.

### 중앙대가 텍스트로만 답하는 경우

중앙대 함수가 평소처럼 문자열을 반환하면 기존 커넥터가 원문을 전달합니다. 중앙대 프롬프트를 수정할 필요가 없습니다. 자율 작업실에서는 메인 [Supervisor](src/super_agent/supervisor/agent.py)가 대화 속에서 중앙대 답을 읽고 다음에 할 일과 공정조건을 스스로 정합니다. 코드는 순서를 정하지 않고, Supervisor가 고른 숫자가 정말 중앙대나 사용자가 말한 것인지만 확인합니다. 6단계 시나리오는 [정해진 절차](src/super_agent/supervisor/cau_text.py)로 읽습니다.

> 생산성을 우선하면 6,000 rpm과 500 mm/min, 표면 품질을 우선하면 4,500 rpm과 420 mm/min을 추천합니다. 두 경우 모두 6 mm 엔드밀에 회당 절입은 0.25 mm입니다.

자율 작업실에서는 메인 Supervisor가 추천받은 조건으로 만들어도 좋은지 사용자에게 먼저 묻습니다. 슬롯 개수와 가공 경로를 아직 듣지 못했으면 이때 함께 묻습니다. 위 예시처럼 추천이 두 가지면 고르게 합니다. “표면 품질”을 선택하면 중앙대를 다시 호출하지 않고 앞선 슬롯 개수와 깊이를 유지해 SKKU에 4,500 rpm과 420 mm/min을 전달합니다. 수치는 소프트웨어 시험용입니다.

중앙대가 재질 등을 되물으면 Supervisor가 이미 아는 것은 답하고 모르는 것만 사용자에게 묻습니다. 사용자의 답은 같은 `thread_id`로 중앙대에 전하고, 답이 아닌 말이면 그 말에 먼저 답합니다. 숫자만 답해도 됩니다. 회당 절입을 누구도 지정하지 않으면 성균관대 Agent가 되도록 빨리 끝나게 정합니다.

### 중앙대 PC 연결

[중앙대 연동 가이드](wiki/CAU-Integration.md)에 Windows·Ubuntu 실행 방법, 함수 연결 예시와 추가 질문 시험 방법을 정리했습니다.

[중앙대 워커](tools/cau_connector.py)를 기존 중앙대 프로젝트에 두고 해당 PC의 `site.env`에서 `CAU_ENTRYPOINT=supervisor:ask`를 실제 함수에 맞춥니다. `KAFKA_BOOTSTRAP_SERVERS`는 메인 PC와 같은 값을 사용합니다. 기존 워커를 교체할 때 한 프로세스만 실행합니다.

```powershell
python -m pip install a2a-sdk==1.1.2 aiokafka==0.14.0 python-dotenv==1.2.3
python cau_connector.py --check
python cau_connector.py
```

동기 또는 비동기 함수가 `ask(*, thread_id, message)`로 호출됩니다. `--check`는 설정과 함수 인자만 확인합니다. HTTP 서버, 별도 토픽, `progress` 반환값은 필요 없습니다.

문자열을 그대로 반환해도 됩니다. 기존에 `answer`와 `result`를 반환하는 시스템은 다음 형식을 유지할 수 있습니다. 구조화된 추가 질문과 확정 조건을 우선 처리합니다.

```json
{"answer": "판재의 재질은 무엇인가요?", "result": null}
```

채팅은 이 질문을 한 번 표시하고 SKKU 호출을 보류합니다. 다음 입력은 같은 `thread_id`와 새 요청 ID로 전달됩니다. 중앙대 Supervisor도 이 ID로 대화를 이어가야 합니다. 조건이 확정되면 아래 형태로 답합니다. 숫자는 통신 시험용입니다.

```json
{
  "answer": "지정하신 재질과 공구에 맞춰 조건을 정했습니다.",
  "result": {
    "spindle_speed_rpm": 4500,
    "feed_rate_mm_min": 420,
    "tool_diameter_mm": 6,
    "step_down_mm": 0.2
  }
}
```

구조화된 `result`에는 회전수와 이송속도가 필수입니다. 작업실의 슬롯 가공에는 공구 지름도 필요하며, 사용자가 직접 지정할 수 있습니다. 회당 절입 깊이가 있으면 함께 전달합니다. 네 수치를 `result.conditions`에 묶은 형식과 기존 표 응답도 읽습니다.

커넥터가 원문을 A2A `process_plan.cau_report.messages`에 넣습니다. 문자열만 반환하면 `operations`는 비어 있습니다. 구조화된 질문은 `cau_report.metadata.needs_input`이 참이고, 구조화된 확정 조건은 `operations[0].parameters`에 들어갑니다. Kafka 요청·응답 토픽은 유지됩니다.

### UNIST PC 연결

[UNIST 연동 가이드](wiki/UNIST-Integration.md)에 별도 워커 실행 위치, Unity 연결 순서와 경로점 요청·결과 대조 방법을 정리했습니다. UNIST 워커 실행 명령은 해당 기관의 코드에서 실행하세요.

### 메인 Supervisor LLM 설정

중앙대의 자유 형식 답변을 해석하려면 메인 PC에서 모델을 켭니다. AWS 모드는 `site.env`, 로컬 모드는 `.env`에 설정하고 Supervisor를 다시 시작합니다. `SUPERVISOR_MODE`는 `autonomous` 또는 `scenario`로 두세요. 기본 모델은 OpenRouter의 Claude Sonnet 5.6이라 첫 줄과 키만 적어도 됩니다. `reasoning_effort`를 `low`로 두면 판단 한 번이 2~3초에 끝납니다.

```dotenv
WORK_LLM_ENABLED=true
SUPERVISOR_AGENT_MODEL=openrouter:anthropic/claude-sonnet-5.6
SUPERVISOR_AGENT_KWARGS={"reasoning_effort":"low"}
OPENROUTER_API_KEY=<메인 PC의 OpenRouter 키>
```

다른 제공자도 `제공자:모델명`과 해당 API 키를 설정해 사용할 수 있습니다. `SUPERVISOR_AGENT_URL`은 OpenAI 호환 기본 주소를 직접 지정할 때 사용합니다. 모델을 켜면 대화와 중앙대 원문, 공정조건과 3D 검토 이미지가 모델 제공자에게 전달될 수 있습니다. 키와 브로커 주소는 Git에 포함되지 않는 실제 설정 파일에만 저장하세요.

기본 설정은 `WORK_LLM_ENABLED=false`입니다. 규칙 모드에서도 기존 구조화 응답을 처리할 수 있습니다. 중앙대가 문자열만 반환한 경우에는 모델이 꺼져 있거나 호출 또는 수치 대조에 실패하면 SKKU 계산을 보류합니다.

## 대화와 통신 기록

넓은 화면에서는 왼쪽 60%에 관계도와 작업 결과를, 오른쪽 40%에 **작업 대화**를 표시합니다. 화면 폭이 960px 미만이면 상단의 **대화** 버튼으로 채팅창을 엽니다. [아이콘](src/ui/icon/README.md)은 프로젝트에서 직접 제공합니다.

- 관계도의 청록색 선이 요청과 응답 방향을 표시합니다. 응답이 끝나면 회색으로 돌아오며 오류는 잠시 빨간색으로 표시됩니다. 과거 통신을 선택해도 실시간 경로는 그대로 유지됩니다. 미등록 기관은 흐리게 표시됩니다.
- 기관 이름을 누르면 Agent Card를 확인할 수 있습니다. **통신 기록**에서 요청·응답 요약과 상세 JSON을 확인합니다. 대화 내 단계나 통신 기록 버튼으로도 이동할 수 있습니다.
- **새 대화** 옆의 시계 아이콘에서 통신별 내역을 확인합니다. 서버가 재시작되거나 오래된 기록이 정리되면 이력이 초기화됩니다.

오른쪽 위 톱니바퀴에서 연결 상태와 Kafka 점검을 확인합니다. **직접 실행**에서 기능별 작업과 전체 워크플로를 실행할 수 있습니다. 직접 실행은 대화의 진행 단계를 변경하지 않습니다.

## 구성과 실행 모드

| 명령 | 메인 PC에서 시작하는 프로세스 | 접속 화면 |
| --- | --- | --- |
| `.\demo.cmd aws main` | Supervisor | [통합 대시보드](http://127.0.0.1:9000/dashboard) |
| `.\demo.cmd local` | Supervisor, SKKU | [로컬 대시보드](http://127.0.0.1:9000/dashboard) |

두 명령 모두 `--no-browser`를 붙일 수 있습니다. 종료할 때는 PowerShell에서 Ctrl+C를 누릅니다. 인자 없는 `.\demo.cmd`는 로컬 모드입니다. 로컬에서 CAU와 UNIST는 실행하지 않으며 6단계 대화에는 세 원격 워커가 필요합니다.

- [분산 구성](config/unist_visit.yaml)에서 원격 워커의 토픽과 장비 작업 범위를 지정합니다. 메인과 세 기관이 같은 Kafka 브로커에 연결되어 있어야 합니다. `aws check`와 `aws ping`은 토픽을 생성하거나 작업을 실행하지 않습니다. 종료 코드 1은 설정·브로커·토픽, 2는 원격 응답, 3은 UNIST 트윈 준비 상태를 확인하라는 뜻입니다.
- [로컬 구성](config/agents.yaml)에서 SKKU의 기능과 Twinverse MCP 주소를 설정합니다. `surface_path_planning`과 `slot_milling`은 MCP 없이 계산할 수 있습니다. `robot_path_planning`, `robot_state_query`, `path_validation`에는 Twinverse MCP가 필요합니다.
- [Supervisor](src/super_agent/README.md)는 요청 ID와 응답을 대조하고 이전 단계의 결과를 다음 기관의 입력으로 변환합니다. A2A 메시지와 작업은 [Kafka 봉투](src/agent_shared/kafka_contracts.py)에 담깁니다. 경로 생성은 SKKU가, 트윈 실행과 승인은 UNIST가 담당합니다.
- [통합 화면](src/ui/index.html)은 `/dashboard`, `/client`, `/dashboard/work`에서 열 수 있습니다. 세 주소 모두 같은 서버 설정을 사용합니다.

## SKKU 패키지와 로컬 개발

[SKKU 계산 코드](https://github.com/sepengsu/skku-alchemist-gcode-generator)는 별도 저장소에서 관리합니다. 메인 PC의 `.\demo.cmd setup`은 `uv.lock`에 지정한 Git 커밋을 설치합니다. 기존 사용자도 분리 버전으로 업데이트한 뒤 한 번 실행하세요. AWS 모드는 입력·결과 모델만 불러오며 SKKU 서버를 시작하지 않습니다. `SKKU_PATH_FILE`은 SKKU 워커가 실행되는 PC에서 지정합니다.

[SKKU 연동 가이드](wiki/SKKU-Integration.md)에 별도 PC에서의 실행 방법과 다른 기관을 호출하지 않는 연동 시험을 정리했습니다.

로컬 개발 시 HTTP로 Supervisor와 SKKU를 따로 실행하려면 저장소 루트에서 두 터미널을 사용합니다. `demo.cmd`로 이미 실행 중인 서버와 포트가 겹치지 않게 하세요.

```powershell
.\.venv\Scripts\python.exe -m super_agent.site.local_skku --config config/agents.yaml
.\.venv\Scripts\python.exe -m super_agent.supervisor.app --config config/agents.yaml
```

형제 디렉터리의 Twinverse MCP도 함께 실행하려면 `.\.venv\Scripts\python.exe -m super_agent.supervisor.run_stack --start-twinverse`를 사용할 수 있습니다.

## 테스트

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
node --test tests/test_live_flow.cjs
```

일반 테스트는 외부 워커나 AWS 연결 없이 실행됩니다. `KAFKA_TEST_BOOTSTRAP`을 테스트 전용 브로커로 지정하면 임시 토픽을 생성하고 정리하는 실제 Kafka 연동 시험도 실행됩니다. 운영 브로커는 사용하지 마세요.

Windows에서 일회용 로컬 Kafka를 쓸 때는 `127.0.0.1:포트`와 함께 `KAFKA_TEST_DISPOSABLE=1`을 지정할 수 있습니다. 실행 중인 브로커에서 파일 잠금으로 토픽 삭제가 실패하는 경우를 위해 테스트 종료 시 토픽을 남깁니다. 브로커를 종료한 뒤 해당 일회용 데이터 디렉터리와 함께 정리합니다.

Chrome이 설치된 PC에서 `uv run --isolated --frozen --with playwright --python 3.12 python -m tools.verify_dashboard_ui`로 두 실행 모드의 대시보드와 Client를 확인할 수 있습니다. 이 테스트는 로컬에서 독립적으로 실행됩니다.
