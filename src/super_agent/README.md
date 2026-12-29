# Supervisor

메인 PC의 [실행 절차](../../README.md)와 [기관별 설정](../../config/unist_visit.yaml)을 사용합니다. AWS에서는 메인 Supervisor가 CAU, [SKKU](https://github.com/sepengsu/skku-alchemist-gcode-generator), UNIST를 원격 A2A/Kafka 워커로 호출합니다. `demo.cmd local`에서만 SKKU HTTP 서버를 함께 시작합니다.

| 경로 | 역할 |
| --- | --- |
| [site/run.py](site/run.py) | 실행 모드 선택, 원격 모드의 토픽 점검 |
| [site/check.py](site/check.py) | 브로커, 토픽, 워커 응답과 UNIST 대기 상태 확인 |
| [supervisor/client.py](supervisor/client.py) | 대화 상태와 입력별 CAU 3회, SKKU 2회, UNIST 1회 호출 |
| [supervisor/agent.py](supervisor/agent.py) | 자율 작업실에서 전체 대화와 이전 중앙대 응답을 바탕으로 조건 및 기관 선택, 결과 검토 및 재시도 |
| [supervisor/cau_text.py](supervisor/cau_text.py) | 6단계 시나리오와 연쇄 실행에서 [중앙대의 자연어 응답](../../wiki/CAU-Integration.md)을 해석하고 필수 항목, 수치 형식과 중복 확인 |
| [supervisor/work_api.py](supervisor/work_api.py) | 작업실 세션, 취소, 이미지 수신, 검토한 파일의 전송 승인 |
| [supervisor/dashboard.py](supervisor/dashboard.py) | 화면 제공, 작업 시작·취소, 이벤트 스트림 |
| [supervisor/registry.py](supervisor/registry.py) | 기능별 Agent 선택과 전송 방식 확인 |
| [supervisor/workflow.py](supervisor/workflow.py) | 요청 검증, 작업 의존 관계와 메모리 상태 |
| [supervisor/executor.py](supervisor/executor.py) | A2A 위임, 결과 검증, 실패와 취소 처리 |
| [supervisor/requests.py](supervisor/requests.py) | 공정 조건과 경로를 다음 기관의 요청으로 변환 |
| [supervisor/kafka_a2a_client.py](supervisor/kafka_a2a_client.py) | 요청 토픽과 응답 토픽 사이에서 ID 대조 |
| [supervisor/telemetry.py](supervisor/telemetry.py) | 대시보드의 실시간 기록과 작업별 JSON 저장 |

## HTTP 인터페이스

`SUPERVISOR_MODE`는 서버 시작 시 읽습니다. `autonomous`가 기본값이며 `/dashboard/api/work` 경로를 엽니다. `scenario`에서는 `/client/api/sessions` 경로를 엽니다. 비활성 대화 API는 등록되지 않으며 세 페이지 주소 모두 지정된 대화만 제공합니다. 통신 조회, 워크플로 직접 실행, 취소는 공통 기능입니다.

- `GET /dashboard`와 `GET /client`, `GET /dashboard/work`는 한 화면을 제공합니다. `POST /dashboard/api/work`로 작업실 세션을 만들고 `GET /dashboard/api/work/{id}`로 조회합니다.
- `POST /dashboard/api/work/{id}/say`는 `text`와 최근 `revision`을 받습니다. 같은 경로의 `picture`와 `cancel`은 3D 이미지와 취소에 사용합니다. `work_turns`는 기관별 작업 ID를 대화와 지시 순서에 연결합니다.
- 대화에서는 모델의 `send_to_unist` 호출로 확인 창을 요청합니다. G-code 탭의 `POST /dashboard/api/work/{id}/offer`는 현재 `revision`, `plan_id`, `kind`(가공용 `real` 또는 시험용 `lifted`)만 받습니다. 두 경로 모두 기본은 가공용입니다. 서버가 검토한 계획에서 파일과 요청문을 정하고, 별도의 `confirm`은 현재 제안의 `id`와 불리언 `yes`만 받습니다.
- `GET /client`에서 입력을 보내면 `POST /client/api/sessions/{id}`가 한 단계만 실행합니다. 대화는 `POST /client/api/sessions`로 생성하고 `GET /client/api/sessions/{id}`로 조회합니다.
- `GET /dashboard`는 진행 중인 작업과 A2A 통신을 보여 줍니다. `GET /dashboard/api/snapshot`의 `client_turns`는 보관 중인 작업 ID에 해당하는 Client 단계, 답변, 주요 수치를 담습니다. 대화는 작업 요청의 `thread_id`로 구분합니다. `POST /dashboard/api/workflows`는 비동기로 작업을 시작합니다. `POST /dashboard/api/workflows/{global_task_id}/cancel`은 실행 중인 작업을 취소합니다.
- `POST /workflow`는 작업 완료까지 기다리며 `GET /workflow/{global_task_id}`는 메모리에 저장된 작업 상태를 반환합니다. `direct`는 단일 기능, `process_then_robot`은 공정 계획과 로봇 경로, `process_path_execution`은 공정 조건과 표면 경로 및 UNIST 실행을 연결합니다.
- `GET /health`는 활성화된 기능 목록을 반환합니다. `GET /.well-known/agent-card.json`에서 Supervisor의 A2A Agent Card를 읽을 수 있습니다.

Kafka에 실리는 요청은 [KafkaRequestEnvelope](../agent_shared/kafka_contracts.py)의 `task.message`에 A2A Message를 담습니다. 원격 워커는 `correlation_id`, `request_id`, `global_task_id`를 그대로 유지하고 응답의 `task`에 A2A Task를 담아 반환합니다. 처리 중에는 진행 상태를 계속 전송합니다.

## UNIST 파일 전송

자율 작업실은 승인 후 서버에 보관한 검토 결과로만 `gcode_machining` 요청을 만듭니다. 일반 `/workflow`와 외부 A2A 요청은 파일 전송을 승인할 수 없습니다. [메시지 형식과 수신 방법](../../unist/README.md)을 확인하세요. 첫 응답은 20초, G-code 전송의 전체 응답 대기는 30분입니다. 파일과 서명은 일반 통신 기록에 남기지 않습니다.
