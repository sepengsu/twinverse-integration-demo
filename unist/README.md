# UNIST A2A Guide

성균관대 Supervisor가 UNIST Agent에게 가공을 부탁하는 방법입니다. **A2A 메시지 하나에 부탁의 말과 G-code 파일을 함께 담아** Kafka로 보냅니다.

| 항목 | 값 |
| --- | --- |
| Kafka 주소와 토큰 | 따로 알려 드립니다 |
| 요청이 오는 토픽 | `a2a.unist_task.request` |
| 답을 넣을 토픽 | `a2a.supervisor.reply` |

## 1. 이렇게 보냅니다

```json
{
  "schema_version": "1.0",
  "request_id": "REQ-DIRECT-WORK-3f2a91-4",
  "global_task_id": "WORK-3f2a91-4",
  "correlation_id": "0b6d0c7e5f6c4f0c8c0e6d1f0a2b3c4d",
  "source_agent": "supervisor",
  "target_agent": "unist_task",
  "capability": "gcode_machining",
  "reply_topic": "a2a.supervisor.reply",
  "signature": "d0572342eb1e82c63ec2303783f83621a88633ef2a76d2b9c4d307cb3caee85d",
  "task": {
    "message": {
      "messageId": "8a1f5c0e2b7d4e6f9a3b1c5d7e9f0a2b",
      "role": "ROLE_USER",
      "parts": [
        {
          "text": "시험용 G-code입니다. 파일 수신만 확인해 주세요."
        },
        {
          "data": {
            "file": {
              "filename": "WORK-example-test.nc",
              "content": "JQolCg=="
            }
          }
        }
      ]
    }
  }
}
```

- `task.message`가 A2A 메시지입니다. `parts`의 `text`가 부탁의 말, `data.file`이 파일입니다.
- `content`는 파일 내용을 base64로 바꾼 글자입니다. 풀어서 `filename`으로 저장하면 바로 쓸 수 있는 `.nc`입니다. 예시는 짧게 줄인 것입니다.
- 작업실에서 기본으로 선택하는 파일은 가공용입니다. 시험용 파일은 `-test.nc`로 끝나며 사용자가 따로 선택합니다. 두 종류 모두 전송 전에 확인 창에서 승인해야 합니다. 이 문서의 수신기는 파일만 저장합니다.
- `signature`는 성균관대 Supervisor가 보낸 것이 맞는지 확인하는 서명입니다. 아래 3번에서 설명합니다.

## 2. 이렇게 답해 주세요

`a2a.supervisor.reply`에 넣어 주세요. 위의 번호 세 개는 받은 값을 그대로 옮깁니다. `text`에 적은 글이 대화창에 UNIST의 말로 나옵니다.

```json
{
  "correlation_id": "0b6d0c7e5f6c4f0c8c0e6d1f0a2b3c4d",
  "global_task_id": "WORK-3f2a91-4",
  "request_id": "REQ-DIRECT-WORK-3f2a91-4",
  "source_agent": "unist_task",
  "task": {
    "id": "UNIST-1",
    "status": {
      "state": "TASK_STATE_COMPLETED",
      "message": {"messageId": "UNIST-1-2", "role": "ROLE_AGENT", "parts": [{"text": "파일을 저장했습니다. 장비는 실행하지 않았습니다."}]}
    }
  }
}
```

| 언제 | `state` |
| --- | --- |
| 받은 즉시. 20초 안에 한 번은 꼭 보내 주세요. 하는 중에 새 글로 또 보내셔도 됩니다 | `TASK_STATE_WORKING` |
| 다 끝났을 때. 30분까지 기다립니다 | `TASK_STATE_COMPLETED` |
| 하지 않기로 했거나 하다가 실패했을 때 | `TASK_STATE_REJECTED`, `TASK_STATE_FAILED` |
| 먼저 물어볼 것이 있을 때. 작업이 보류됩니다. 담당자와 조건을 확인하고 새 계획으로 다시 승인하세요 | `TASK_STATE_INPUT_REQUIRED` |

같은 토픽으로 두 가지 짧은 연락도 옵니다. 둘 다 `task`에 메시지가 없습니다.

- `"operation": "ping"`: 켜져 있는지 묻습니다. 5초 안에 `task` 대신 `"agent": {"card": {}, "health": {"status": "ok"}}`를 넣어 답해 주세요.
- `"operation": "cancel"`: 사용자가 취소했습니다. `request_id`가 같은 일을 멈추고 `TASK_STATE_CANCELED`로 답해 주세요.

## 3. 서명을 확인해 주세요

파일 전송은 서명이 일치할 때만 접수합니다. 성균관대와 UNIST가 같은 토큰을 하나씩 가집니다. 토큰은 메시지에 싣지 않으니 다른 곳에 보내거나 적지 말아 주세요.

- 서명할 글은 `request_id`, `text`, `filename`, `content` 네 값을 이 순서로 줄바꿈(`\n`) 하나씩을 사이에 두고 이은 것입니다.
- `signature`는 토큰을 열쇠로 그 글을 HMAC-SHA256으로 계산해 16진수 소문자로 적은 것입니다. 글과 토큰은 모두 UTF-8입니다. 1번 예시의 서명은 토큰이 `example`일 때의 값이니 맞춰 보실 수 있습니다.
- 서명이 없거나 다르면 하지 말고 `TASK_STATE_REJECTED`로 답해 주세요.
- 같은 `request_id`는 한 번만 처리하세요. 수신기는 요청 번호별 저장 폴더로 재시작 후에도 중복을 거부합니다.

`ping`과 `cancel`에는 서명이 없습니다.

## 4. UNIST에서 수신 전용으로 시험하기

[receive.py](receive.py)는 Python 3.11 이상에서 동작하는 독립 수신기입니다. 수신한 파일을 `received/<요청 ID의 SHA-256>/`에 저장하고 결과를 답합니다. 별도의 Supervisor 설치나 모델 API 키는 필요 없습니다. 파일을 가공기로 전달하거나 장비를 실행하지 않습니다.

1. 메인 PC에서는 `site.env`에 `SUPERVISOR_MODE=autonomous`, `KAFKA_BOOTSTRAP_SERVERS`, `UNIST_TOKEN`을 설정한 뒤 `.\demo.cmd aws main`으로 시작합니다.
2. UNIST PC에는 같은 브로커 주소와 같은 토큰을 환경 변수 `KAFKA_BOOTSTRAP_SERVERS`, `UNIST_TOKEN`으로 설정합니다. 예시 토큰은 시험 벡터로만 사용합니다. 실제 값은 별도로 안전하게 공유하고 Git에 넣지 마세요.
3. UNIST PC에서 `receive.py`가 있는 폴더로 이동하고 아래 명령을 실행합니다. 동일 토픽의 기존 워커와 동시에 실행하지 마세요.

```powershell
python -m pip install aiokafka
python receive.py
```

4. 자율 작업실에서 검토를 마친 뒤 G-code 탭에서 **시험용 G-code**를 선택하고 **UNIST에 보내기**를 누릅니다. 확인창에 표시된 요청문과 파일명을 확인하세요. 취소하거나 5분 동안 승인하지 않으면 전송하지 않습니다.
5. 채팅에서 수신 결과를 확인하고 원본과 저장 파일의 바이트를 비교하세요. 파일 수신만 확인한 상태에서 기계 동작이나 장비 정지가 완료되었다고 판단하지 마세요.

## 5. 기존 UNIST Agent와 함께 사용하기

- 6단계 Unity 경로 실행은 기존 `task_execution`을 유지합니다. 두 기능을 한 PC에서 함께 쓸 때는 기존 단일 워커가 `capability`로 분기하여 `gcode_machining`만 `Receiver.receive(raw, send)`로 전달합니다. 예제 단독 실행은 Unity 요청을 거절합니다.
- 현장 시스템에서 수신만 하는 경우 응답 문장에 이 사실을 명시합니다. 현장 작업은 별도의 작업자 승인과 상태 확인이 필요합니다. 파일 수신 예제의 취소는 수신 작업만 대상으로 하며 장비 비상정지 기능이 아닙니다.
- 수신기는 시작 후 도착한 요청만 처리합니다. 재전송하기 전에는 현장 상태부터 확인하세요. 저장된 중복 방지 기록을 임의로 지우지 마세요.
- 응답에는 원래의 세 가지 요청 번호를 그대로 사용합니다. 메시지 서명은 G-code 요청의 네 필드에 적용되며, 브로커 접근 권한과 전송 구간 보호는 Kafka 배포 설정에서 별도로 관리합니다.
