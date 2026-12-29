# 성균관대 SKKU Agent 연결

메인 PC에서는 [Twinverse Supervisor](https://github.com/sepengsu/twinverse-integration-demo/tree/unist-gcode), 성균관대 PC에서는 [SKKU Alchemist G-code Generator](https://github.com/sepengsu/skku-alchemist-gcode-generator/tree/unist-gcode)를 실행합니다. 두 PC는 AWS Kafka를 통해 A2A 요청과 응답을 주고받습니다. SKKU PC에는 HTTP 서버, 중앙대 또는 UNIST 코드가 필요 없습니다. 부탁을 읽고 홈의 배치를 정하는 모델(Claude Sonnet 5.6)을 쓰려면 OpenRouter 키가 필요합니다.

## 1. 성균관대 PC

Git, uv, Python 3.12를 준비한 뒤 아래 저장소를 받습니다.

```sh
git clone -b unist-gcode https://github.com/sepengsu/skku-alchemist-gcode-generator.git
cd skku-alchemist-gcode-generator
```

| 단계 | Windows PowerShell | Ubuntu |
| --- | --- | --- |
| 최초 설치 및 업데이트 | `.\demo.cmd setup` | `uv sync --frozen --python 3.12` |
| 설정 파일 준비 | setup이 없는 파일만 만듭니다. | `test -f site.env \|\| cp site.env.example site.env` |
| 설정 검사 | `.\demo.cmd aws check` | `uv run --frozen skku-worker --check` |
| 워커 시작 | `.\demo.cmd aws skku` | `uv run --frozen skku-worker` |

설치 후 검사 전에 SKKU 저장소 루트의 `site.env`에 메인과 동일한 브로커 주소와 OpenRouter 키를 넣습니다. 실제 파일은 저장소에 올리지 마세요.

```dotenv
KAFKA_BOOTSTRAP_SERVERS=<호스트>:<포트>
OPENROUTER_API_KEY=<성균관대 PC의 OpenRouter 키>
```

키를 비우면 LLM 없이 정해 둔 방식으로 계산만 합니다. 모델이 답하지 않을 때도 계산만으로 답하며, SKKU 창에 `LLM 없이 답합니다`와 이유가 나옵니다.

자체 표면 경로 CSV를 사용할 때는 이 파일에 `SKKU_PATH_FILE=path.csv`를 추가합니다. 상대 경로는 SKKU의 설정 파일이 있는 폴더를 기준으로 합니다. 메인 PC의 경로를 그대로 전달하지 않습니다.

SKKU의 `check`는 파일과 설정을 검사합니다. 워커를 실행하고 `Kafka 서버에 연결됐습니다: a2a.skku_path.request`가 출력되는지 확인하세요. 같은 토픽을 듣는 SKKU 워커는 하나만 실행합니다. 워커를 옮길 때는 기존 PC에서 Ctrl+C로 종료한 뒤 새 PC에서 시작합니다.

## 2. 메인 PC

통합 프로젝트의 `unist-gcode` 브랜치에서 실행합니다. 이전 통합 버전을 사용하던 PC도 업데이트 후 `setup`을 한 번 실행합니다. 이 명령은 `uv.lock`에 지정된 SKKU 패키지를 설치합니다. AWS 모드에서는 해당 패키지의 데이터 모델만 사용합니다.

```powershell
.\demo.cmd setup
# 메인 PC의 site.env에 브로커 주소와 필요한 Supervisor 설정을 입력합니다.
.\demo.cmd aws check
.\demo.cmd aws ping
.\demo.cmd aws main
```

- 메인 `check`는 기관별 요청 토픽 3개와 공통 응답 토픽 1개를 검사합니다.
- `ping`의 `agents.skku_robot.online`은 워커가 `plan_only` 모드에서 두 계산 기능을 제공하는지 확인합니다. CAU 또는 UNIST가 꺼져 있으면 전체 `round_trip`은 거짓일 수 있습니다.
- `aws main`은 통합 대시보드와 Supervisor를 실행합니다. SKKU의 로컬 HTTP 포트 9001은 사용하지 않습니다.
- 단일 PC에서 개발할 때는 `.\demo.cmd local`을 실행합니다. 이 경우에만 SKKU HTTP 앱이 함께 시작됩니다.

## 3. 통신 내용

| 방향 | 토픽 | 내용 |
| --- | --- | --- |
| Supervisor → SKKU | `a2a.skku_path.request` | 대상 `skku_robot`, 기능 `slot_milling` 또는 `surface_path_planning` |
| SKKU → Supervisor | `a2a.supervisor.reply` | A2A Task 상태 및 `slot_plan` 또는 `surface_path` 결과 |

메인 Supervisor와 SKKU가 `global_task_id`, `request_id`, `correlation_id`와 발신 기관을 대조합니다. 슬롯 요청의 `message`에는 부탁의 말을, 정해진 숫자는 `input`에 넣습니다. SKKU Agent는 비어 있는 배치를 정해 가공용 `gcode`, 시험용 `lifted_gcode`, 슬롯 좌표, 측정값과 자기 말로 쓴 답 `message`를 반환합니다. 6단계 시나리오에서는 표면 경로의 `targets[]`를 메인이 다시 UNIST로 보냅니다. SKKU는 G-code를 UNIST에 보내거나 장비를 실행하지 않습니다. 작업실에서 사용자가 확인하면 메인 PC가 UNIST 시스템에 올립니다.

## 4. 중앙대와 UNIST 없이 SKKU만 시험

메인과 SKKU 워커를 켠 뒤 메인 PC의 새 PowerShell 창에서 실행합니다. 아래는 소프트웨어 검증용 예시입니다. PowerShell은 로컬 Supervisor에 요청하고 Supervisor가 Kafka로 SKKU를 호출합니다.

```powershell
$job = @{
    global_task_id = "SKKU-CHECK-" + [guid]::NewGuid().ToString("N")
    workflow_mode = "direct"
    agent_id = "skku_robot"
    capability = "slot_milling"
    goal = "Verify SKKU slot plan"
    input = @{ message = "Please spread the slots evenly over the whole plate."; input = @{
        slot_count = 3
        depth_mm = 1
        tool_diameter_mm = 6
        spindle_speed_rpm = 4500
        feed_rate_mm_min = 420
        step_down_mm = 0.25
    } }
}
$result = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:9000/workflow -ContentType 'application/json' -Body ($job | ConvertTo-Json -Depth 6)
$result.status
$result.artifacts.slot_plan.possible
$result.artifacts.slot_plan.gcode
```

정상이라면 `completed`, `True`와 G-code가 출력됩니다. 대시보드의 통신 기록에 SKKU 요청과 응답이 각각 하나씩 표시되고 작업 ID가 같은지 확인하세요. 응답이 없으면 양쪽의 브로커 주소, 토픽 이름, 워커 실행 여부부터 확인합니다.

## 5. 실제 PC 분리 후 점검

- [ ] 메인 PC에서 기존 SKKU 워커가 꺼져 있고 성균관대 PC에 한 개만 실행 중입니다.
- [ ] `agents.skku_robot.online`이 참이고 두 계산 기능이 표시됩니다.
- [ ] 슬롯 G-code가 반환되며 채팅 작업에서 3D 미리보기가 재생됩니다.
- [ ] 6단계 시나리오의 4·5단계는 SKKU에 요청하고 6단계에서만 UNIST의 승인 절차로 이어집니다.

[중앙대 가이드](https://github.com/sepengsu/twinverse-integration-demo/wiki/CAU-Integration) · [UNIST 가이드](https://github.com/sepengsu/twinverse-integration-demo/wiki/UNIST-Integration)
