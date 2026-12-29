# UNIST Unity 시뮬레이션을 AWS Kafka에 연결하기

메인 PC는 `jaewon-integration`을 사용합니다. UNIST PC는 별도의 Python 워커, 작업자 콘솔, TCP 클라이언트가 포함된 Unity 환경을 사용합니다. 아래 실행 명령은 [UNIST 워커가 있는 unist-gcode 버전](https://github.com/sepengsu/twinverse-integration-demo/tree/bc7ac4fde22fc6c9231e6dae0985e5b5ac177257/src/unist)을 기준으로 확인했습니다.

[메인 PC 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/README.md) · [UNIST 워커 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/bc7ac4fde22fc6c9231e6dae0985e5b5ac177257/src/unist/README.md) · [중앙대 연동](https://github.com/sepengsu/twinverse-integration-demo/wiki/CAU-Integration)

## 1. 먼저 실행할 흐름 선택

| 원하는 작업 | 현재 처리 방식 | UNIST로 전달되는 내용 |
| --- | --- | --- |
| 6단계 시나리오에서 트윈 실행 | 메인 PC의 `SUPERVISOR_MODE=scenario` | SKKU 표면 경로의 `targets[]`, 좌표계, 이송속도와 회전수를 Kafka로 전달합니다. |
| 자율 작업실에서 슬롯 G-code 확인 | 메인 PC의 `SUPERVISOR_MODE=autonomous` | 대시보드에서 `.nc`를 검토·저장합니다. UNIST 워커를 자동 호출하지 않습니다. |
| 작업실의 G-code를 UNIST에 올리기 | `AARB_URL`과 `AARB_TOKEN` 설정 후 대화에서 시키고 확인 창에서 누름 | `.nc`가 UNIST 시스템(AARB)에 HTTP로 올라가고 UNIST Agent가 받아 이어서 처리합니다. Kafka 워커는 필요 없습니다. |

브라우저에 보이는 [갠트리 모델](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/ui/models/README.md)은 G-code를 로컬에서 재생합니다. 이 모델이 움직여도 원격 Unity의 연결 상태나 실행 결과를 알 수 없습니다.

## 2. 네 PC 설정과 실행 순서

### 메인 PC

`jaewon-integration` 저장소 루트에서 `.\demo.cmd setup`을 실행합니다. `site.env`에 공통 브로커를 지정하고 6단계 시연을 위해 아래 모드를 설정합니다. 이미 실행 중이라면 변경 후 Supervisor를 다시 시작합니다.

```dotenv
KAFKA_BOOTSTRAP_SERVERS=<공통 브로커 호스트>:<포트>
SUPERVISOR_MODE=scenario
```

### 중앙대 PC

[중앙대 가이드](https://github.com/sepengsu/twinverse-integration-demo/wiki/CAU-Integration)에 따라 기존 Supervisor에 연결한 `cau_connector.py`를 실행합니다. 6단계 대화와 중앙대 응답 점검에 필요합니다.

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

## 5. G-code 파일 전달 범위

작업실에서 만든 G-code는 Kafka가 아니라 UNIST 시스템(AARB)에 올려 전달합니다(2026-12-29 결정). 메인 PC에 `AARB_URL`과 `AARB_TOKEN`을 설정하고, 검토가 끝난 뒤 대화에서 “UNIST에 올려 줘”라고 하거나 **G-code** 탭의 버튼을 누릅니다. [AARB 클라이언트](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/super_agent/supervisor/aarb.py)는 파일을 등록한 뒤 다시 읽어 원본과 비교합니다.

UNIST Agent는 올라온 파일만 보고 처리합니다. 그래서 시험용(`O4002`, `-test.nc`)인지 가공용(`O4003`)인지, 공구 지름, 스핀들, 바이스 확인 사항을 파일 앞부분에 적습니다. 내용이 같은 파일은 새로 올라온 것으로 치지 않아 만든 시각도 함께 적습니다. UNIST가 처리한 결과는 작업실로 돌아오지 않습니다.
