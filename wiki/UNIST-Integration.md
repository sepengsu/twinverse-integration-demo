# AWS Kafka로 UNIST에 G-code 전송하기 및 Unity 연결하기

메인 PC는 `jaewon-integration`을 사용합니다. **시험용 파일만 전송하려면 아래 5절**을 보세요. Unity 시연을 위한 UNIST PC는 별도의 Python 워커, 작업자 콘솔, TCP 클라이언트가 포함된 Unity 환경을 사용합니다. 아래 실행 명령은 [UNIST 워커가 있는 unist-gcode 버전](https://github.com/sepengsu/twinverse-integration-demo/tree/bc7ac4fde22fc6c9231e6dae0985e5b5ac177257/src/unist)을 기준으로 확인했습니다.

[메인 PC 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/README.md) · [UNIST 워커 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/bc7ac4fde22fc6c9231e6dae0985e5b5ac177257/src/unist/README.md) · [중앙대 연동](https://github.com/sepengsu/twinverse-integration-demo/wiki/CAU-Integration)

## 1. 먼저 실행할 흐름 선택

| 원하는 작업 | 현재 처리 방식 | UNIST로 전달되는 내용 |
| --- | --- | --- |
| 6단계 시나리오에서 트윈 실행 | 메인 PC의 `SUPERVISOR_MODE=scenario` | SKKU 표면 경로의 `targets[]`, 좌표계, 이송속도와 회전수를 Kafka로 전달합니다. |
| 자율 작업실에서 슬롯 G-code 확인 | 메인 PC의 `SUPERVISOR_MODE=autonomous` | 대시보드에서 `.nc`를 검토·저장합니다. UNIST 워커를 자동 호출하지 않습니다. |
| UNIST로 G-code 전송 | 자율 작업실에서 검토 후 사용자가 전송 확인 | `gcode_machining`으로 요청문과 서명된 .nc 파일을 보냅니다. 수신 예제는 파일만 저장합니다. |

브라우저에 보이는 [갠트리 모델](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/ui/models/README.md)은 G-code를 로컬에서 재생합니다. 이 모델이 움직여도 원격 Unity의 연결 상태나 실행 결과를 알 수 없습니다.

## 2. 네 PC 설정과 실행 순서

### 메인 PC

`jaewon-integration` 저장소 루트에서 `.\demo.cmd setup`을 실행합니다. `site.env`에 공통 브로커를 지정하고 6단계 시연을 위해 아래 모드를 설정합니다. 이미 실행 중이라면 변경 후 Supervisor를 다시 시작합니다.

```dotenv
KAFKA_BOOTSTRAP_SERVERS=<공통 브로커 호스트>:<포트>
SUPERVISOR_MODE=scenario
```

### 중앙대 PC

[중앙대 가이드](https://github.com/sepengsu/twinverse-integration-demo/wiki/CAU-Integration)에 따라 기존 CAU 앱에서 `serve_run_agent` 또는 `serve_kafka`로 워커를 하나만 시작합니다. 6단계 대화의 1~3단계는 중앙대가 담당합니다.

### 성균관대 PC

[SKKU 가이드](https://github.com/sepengsu/twinverse-integration-demo/wiki/SKKU-Integration)에 따라 별도 저장소에서 `.\demo.cmd aws skku`를 실행합니다. 메인 Supervisor는 `a2a.skku_path.request`로 표면 경로를 요청하고, 응답에서 `targets[]`를 추출해 UNIST에 전달합니다.

### UNIST PC

1. `src/unist`가 들어 있는 UNIST 워커 프로젝트에서 `.\demo.cmd setup`을 실행합니다. `site.env`의 `KAFKA_BOOTSTRAP_SERVERS`를 메인 PC와 맞춥니다.
2. 첫 번째 PowerShell 창에서 다음 명령을 실행하고 워커를 유지합니다.

```powershell
.\demo.cmd aws check
.\demo.cmd aws unist
```

3. UNIST에서 준비한 TCP 클라이언트 포함 Unity 프로젝트의 `Assets/GantryRobotArm/Scenes/GantryRobotArm.unity`를 열고 Play를 누릅니다. 워커와 Unity는 UNIST PC 내부에서 기본 `127.0.0.1:9103`으로 연결됩니다. Kafka 브로커 주소와 이 포트는 용도가 다릅니다.
4. 같은 Windows 계정의 두 번째 창에서 작업자 콘솔을 열고 Unity 연결이 한 개이며 실행기가 `unity`인지 확인합니다.

```powershell
.\demo.cmd operator
```

### 메인 PC에서 연결 확인 후 시연

```powershell
.\demo.cmd aws check
.\demo.cmd aws ping
.\demo.cmd aws main
```

`check`는 브로커와 토픽을 검사합니다. `ping`은 상태만 조회합니다. `round_trip=true`는 세 기관의 워커가 응답했다는 뜻이고, `unity_ready=true`는 실제 Unity 실행기가 대기 중임을 나타냅니다.

[대시보드](http://127.0.0.1:9000/dashboard)에서 중앙대 조건 협의 3회, SKKU 표면 경로 계산 2회를 진행합니다. 마지막 요청을 보내면 UNIST 콘솔에서 작업 번호, 원점, 좌표 범위와 조건을 확인하고 시뮬레이션을 승인하거나 거절합니다. 추가 질문이 오면 같은 단계에서 답합니다.

## 3. 통신 기록 읽기

`Supervisor → AWS Kafka → UNIST 워커 → 로컬 TCP → Unity` 순서로 요청이 전달됩니다. 워커가 결과를 받아 Kafka로 회신합니다.

| 항목 | 값 |
| --- | --- |
| 요청 토픽 / 수신자 | `a2a.unist_task.request` / `unist_task` |
| A2A 기능 / 실행 모드 | `task_execution` / `unity_simulation` |
| 응답 토픽 / 결과 이름 | `a2a.supervisor.reply` / `task_result` |
| 요청과 응답 대조 | Kafka의 `correlation_id`와 작업의 `global_task_id`, `request_id`, `path_id`를 확인합니다. |

아래는 **A2A 메시지 안의 요청 본문과 결과 예시**입니다. 통신 기록과 비교하기 위한 시뮬레이션 데이터입니다. Kafka 봉투와 A2A 작업 정보는 SDK와 워커가 처리하므로 이 JSON만 토픽에 직접 발행하지 마세요.

### 경로점 요청

```json
{
  "schema_version": "1.0",
  "request_id": "REQ-EXEC-TEST-01",
  "global_task_id": "TEST-01",
  "capability": "task_execution",
  "execution_mode": "unity_simulation",
  "path_id": "PATH-01",
  "scene_id": "GantryRobotArm",
  "robot_id": "unist_gantry_5axis",
  "frame_id": "work_origin",
  "unit": "mm",
  "tool_direction": [0, 0, -1],
  "feed_rate_mm_min": 300,
  "spindle_speed_rpm": 4500,
  "targets": [
    {"target_id": "P1", "role": "approach", "position": [0, 0, 10]},
    {"target_id": "P2", "role": "pass_start", "position": [0, 0, 0]},
    {"target_id": "P3", "role": "pass_end", "position": [5, 0, 0]},
    {"target_id": "P4", "role": "retract", "position": [5, 0, 10]}
  ]
}
```

### 작업자가 승인하고 시뮬레이션을 마친 경우

```json
{
  "schema_version": "1.0",
  "artifact_type": "task_result",
  "request_id": "REQ-EXEC-TEST-01",
  "global_task_id": "TEST-01",
  "path_id": "PATH-01",
  "status": "completed",
  "execution_mode": "unity_simulation",
  "executor": "unity",
  "operator_approved": true,
  "simulation_completed": true,
  "machine_motion": "none",
  "feed_rate_mm_min": 300,
  "spindle_speed_rpm": 4500,
  "path_length_mm": 25,
  "planned_seconds": 5,
  "progress": 1
}
```

`status`는 완료 `completed`, 작업자 거절 `rejected_by_operator`, 중지 `stopped`, 실패 `failed`를 구분합니다. `operator_approved`와 `simulation_completed`를 따로 확인하세요. 이 시나리오의 `machine_motion`은 `none`입니다.

요청을 생성하는 [Supervisor 코드](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/super_agent/supervisor/requests.py)와 [요청·결과 형식](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/agent_shared/task_contracts.py), [UNIST 수신 코드](https://github.com/sepengsu/twinverse-integration-demo/blob/bc7ac4fde22fc6c9231e6dae0985e5b5ac177257/src/unist/agent_adapter.py)를 함께 참고하세요.

## 4. 현장 체크리스트와 문제 해결

- [ ] `check` 실패 시 네 PC의 브로커 호스트와 포트, 세 요청 토픽과 공통 응답 토픽을 대조합니다.
- [ ] `round_trip=false`이면 어느 워커가 응답하지 않았는지 확인합니다. 기관별로 같은 요청을 받는 워커가 중복 실행 중인지 확인합니다.
- [ ] `round_trip=true`이고 `unity_ready=false`이면 Unity Play, 실행기 종류, 로컬 TCP 포트와 진행 중인 작업을 확인합니다.
- [ ] 승인 시험에서 SKKU의 최종 `path_id`가 UNIST 요청과 결과에 이어지는지 확인합니다. 거절 시험에서는 `rejected_by_operator`로 끝나고 성공으로 표시되지 않는지 확인합니다.
- [ ] G-code만 보인다면 메인 PC의 서버 모드와 작업 종류를 확인합니다. 슬롯 계산과 표면 경로 시나리오는 따로 동작합니다.

## 5. G-code 전송과 인증

[UNIST 수신기 및 메시지 규격](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/unist/README.md) · [수신 전용 Python 파일](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/unist/receive.py)

1. 메인 PC에서 `site.env`에 `SUPERVISOR_MODE=autonomous`, 공통 `KAFKA_BOOTSTRAP_SERVERS`, `UNIST_TOKEN`을 설정한 뒤 `.\demo.cmd aws main`을 실행합니다. 토큰은 양쪽 PC에서 동일해야 합니다. 실제 값은 별도로 전달하고 기록이나 Git에 올리지 마세요.
2. UNIST PC에서는 브로커와 토큰을 같은 이름의 환경 변수로 설정합니다. Python 3.11 이상에서 `python -m pip install aiokafka` 후 `python receive.py`를 실행합니다. 기존 Unity 워커가 동일 토픽에서 실행 중이면 수신기를 따로 띄우지 마세요. 두 작업을 함께 처리하려면 기존 워커에서 기능별로 분기합니다.
3. 검토한 파일을 **G-code → 시험용 → UNIST에 보내기**로 선택합니다. 대화에서는 “시험용을 UNIST에 보내 줘”라고 말합니다. 가공용 파일은 명시적으로 선택하세요. 확인창의 파일명과 요청문을 검토하고 5분 안에 승인해야 전송됩니다. AARB 설정은 필요 없습니다.
4. Supervisor가 `request_id`, 요청문, 파일명, Base64 본문을 순서대로 줄바꿈 하나씩으로 연결하고 HMAC-SHA256으로 서명합니다. 토큰이 없으면 보내지 않고, 수신기는 서명 불일치나 처리한 요청을 거절합니다.
5. `a2a.unist_task.request`로 요청을 보내고 `a2a.supervisor.reply`에서 첫 응답을 20초, 전체 작업을 최대 30분 기다립니다. 메인 채팅에서 수신 결과를 확인합니다. 전송 결과가 불확실하면 재요청하기 전에 UNIST 측 기록을 확인하세요.

파일 수신 프로그램은 장비를 제어하지 않습니다. 장비를 움직이려면 현장 확인과 별도 승인이 필요합니다. 취소 응답만으로 장비 정지를 판단하지 마세요. 6단계 Unity 실행은 기존의 `task_execution`과 현장 승인 절차를 그대로 따릅니다.
