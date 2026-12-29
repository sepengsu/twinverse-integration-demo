# 중앙대 Supervisor를 AWS Kafka에 연결하기

이 가이드는 메인 PC가 `jaewon-integration`을 사용할 때의 연결 방법을 설명합니다. 중앙대 PC에는 기존 공정 추천 시스템을 그대로 두고 Kafka 워커를 하나 실행합니다. 워커가 중앙대 Supervisor 함수를 직접 호출하므로 HTTP 서버를 따로 열 필요가 없습니다.

[메인 PC 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/README.md) · [커넥터 소스](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/tools/cau_connector.py) · [UNIST 연동](https://github.com/sepengsu/twinverse-integration-demo/wiki/UNIST-Integration)

## 1. 중앙대 PC에 두 파일 준비

| 파일 | 준비할 내용 |
| --- | --- |
| `cau_connector.py` | 위 커넥터 소스를 기존 프로젝트의 Supervisor를 import할 수 있는 위치에 복사합니다. |
| `site.env` | 커넥터와 같은 폴더에 아래 두 설정을 작성합니다. 같은 이름의 설정 파일이 있다면 필요한 항목만 병합합니다. |

```dotenv
KAFKA_BOOTSTRAP_SERVERS=<공통 브로커 호스트>:<포트>
CAU_ENTRYPOINT=supervisor:ask
```

브로커는 메인 PC와 같은 값으로 바꿉니다. `http://`는 붙이지 않습니다. 운영체제 환경 변수가 파일보다 우선합니다. 실제 설정과 인증 정보는 저장소에 올리지 마세요.

`supervisor:ask`는 `supervisor.py`의 `ask` 함수를 뜻합니다. 기존 함수가 `ask(*, thread_id, message)`처럼 두 키워드 인자를 받고 아래 형식으로 반환한다면 **함수 경로만 바꾸면 됩니다.** 동기·비동기 함수 모두 지원합니다.

기존 인자 이름이 다르면 프로젝트에 얇은 변환 함수를 두고 `CAU_ENTRYPOINT=cau_adapter:ask`로 지정합니다. 예를 들어 기존 함수가 `run(session_id=..., text=...)`로 호출되고 이미 `answer`와 `result`를 반환할 때는 다음과 같이 연결합니다.

```python
# cau_adapter.py
from supervisor import run

def ask(*, thread_id, message):
    return run(session_id=thread_id, text=message)
```

실제 모듈명과 인자명은 중앙대 코드에 맞춥니다. 내부 반환 형식이 다르면 이 함수에서 두 필드로 변환합니다. 함수를 import할 때 대화 루프나 서버가 자동으로 시작되지 않도록 확인하세요.

## 2. 추가 질문과 최종 조건 반환

`thread_id`는 한 대화에 유지됩니다. 중앙대 Supervisor는 이 값으로 이전 대화와 조건을 찾아야 합니다. 처음에는 목표와 제약이 `message`에 담기며, 추가 질문에 대한 다음 입력은 사용자가 답한 내용만 올 수 있습니다.

정보가 부족하면 다음처럼 답합니다. Python 사전에서는 `null` 대신 `None`을 사용합니다.

```json
{
  "answer": "가공할 판재의 재질을 알려주세요.",
  "result": null
}
```

작업실은 질문을 표시하고 SKKU 호출을 보류합니다. 사용자가 답하면 같은 `thread_id`에 새 `request_id`로 요청합니다. 6단계 시나리오에서는 같은 단계에 머무릅니다.

조건이 확정되면 하나의 후보를 반환합니다. 아래 수치는 메시지 형식과 전달 경로를 확인하기 위한 예시입니다.

```json
{
  "answer": "앞서 알려주신 재질과 공구 지름을 반영했습니다. 회당 절입은 0.25 mm입니다.",
  "result": {
    "spindle_speed_rpm": 4500,
    "feed_rate_mm_min": 420,
    "tool_diameter_mm": 6,
    "step_down_mm": 0.25
  }
}
```

| 필드 | 처리 기준 |
| --- | --- |
| `answer` | 비어 있지 않은 한국어 답변 또는 추가 질문입니다. |
| `spindle_speed_rpm`, `feed_rate_mm_min` | 확정 시 같은 후보의 두 값이 모두 필요합니다. 요청에 명시된 상한을 지킵니다. |
| `tool_diameter_mm` | 작업실의 슬롯 계산에 필요합니다. 사용자가 지정하지 않았다면 중앙대가 제공하거나 추가로 질문합니다. |
| `step_down_mm` | 회당 절입 깊이입니다. 사용자가 지정한 값이 우선하며 양쪽 모두 생략하면 SKKU 기본값은 0.2 mm입니다. 전체 깊이를 초과하면 전체 깊이로 제한됩니다. |

수치는 단위 문자열을 붙이지 않은 양수로 반환합니다. `result: {}`는 추가 질문으로 인식되지 않습니다. JSON 문장 전체를 문자열로 반환하면 조건을 구조화된 값으로 읽을 수 없으므로 Python 사전으로 전달하세요.

### 중앙대 Supervisor에 넣을 프롬프트 예시

```text
이전 대화에 나온 재질, 공구와 제약을 유지한다. 사용자가 수정한 값은 갱신한다.
answer와 result 두 키를 가진 JSON 객체 한 개만 반환한다.
정보가 부족하면 answer에 필요한 질문을 한국어로 쓰고 result를 null로 둔다.
확정 시 answer에는 선택한 이유를 짧게 쓰고 result에는 한 후보의
spindle_speed_rpm과 feed_rate_mm_min을 함께 넣는다.
슬롯 가공은 tool_diameter_mm과 step_down_mm도 확인되는 범위에서 함께 넣는다.
수치는 단위 없는 양수로 쓰고 요청의 상한을 지킨다. 모르는 값은 만들지 않는다.
```

## 3. 실행과 연결 확인

중앙대 프로젝트의 Python 3.12 환경에서 커넥터가 있는 폴더를 엽니다.

```powershell
python -m pip install a2a-sdk==1.1.2 aiokafka==0.14.0 python-dotenv==1.2.3
python cau_connector.py --check
python cau_connector.py
```

`--check`는 설정, 함수 import와 인자를 검사합니다. Kafka 연결과 추천 결과는 워커 실행 후 확인합니다. 같은 요청 토픽을 듣는 구버전 워커는 종료하고 한 프로세스만 유지합니다.

| 구간 | 주고받는 데이터 |
| --- | --- |
| 메인 → 중앙대 | `a2a.cau_process.request`에 A2A `process_planning` 요청을 보냅니다. |
| 커넥터 → 중앙대 함수 | `thread_id`와 `message`를 전달합니다. 함수는 `answer`와 `result`를 돌려줍니다. 별도 `progress`는 필요 없습니다. |
| 중앙대 → 메인 | `a2a.supervisor.reply`에 A2A `process_plan`을 보냅니다. 커넥터가 요청의 `request_id`, `global_task_id`, `correlation_id`를 응답에 유지합니다. |

위의 두 JSON 예시는 **중앙대 함수의 반환값**입니다. 커넥터가 `answer`를 `cau_report.messages`에 넣습니다. 질문이면 `operations`를 비우고 `cau_report.metadata.needs_input`을 참으로 설정합니다. 확정 조건은 `operations[0].parameters`에 넣습니다. 중앙대 코드가 직접 Kafka 메시지를 조립할 필요는 없습니다.

## 4. 세 PC 합동 점검

- [ ] 메인 담당자가 `.\demo.cmd aws check`와 `.\demo.cmd aws ping`을 실행하고 중앙대 응답을 확인합니다. `ping`만으로 실제 공정 추천은 검증되지 않습니다.
- [ ] 메인 PC의 자율 작업실에서 재질 등 필요한 정보 하나를 빼고 요청합니다. 중앙대가 질문했을 때 SKKU가 아직 호출되지 않는지 **통신 기록**에서 확인합니다.
- [ ] 같은 채팅에 답한 뒤 중앙대의 두 요청에서 `thread_id`가 같고 `request_id`가 달라지는지 확인합니다.
- [ ] 사용자가 회당 절입을 지정하지 않은 시험에서 중앙대가 반환한 값을 **가공 조건** 및 SKKU의 슬롯 계획과 대조합니다. 예를 들어 깊이 1 mm, 절입 0.25 mm인 경우 깊이 단계는 4개입니다. 홈 폭에 따라 같은 깊이에서 여러 번 지나갈 수 있습니다.

`--check`에서 실패하면 모듈 검색 경로와 인자명을 먼저 확인합니다. 질문이 반복되면 해당 `thread_id`의 이력이 복원되는지, 조건이 누락되면 숫자의 자료형과 두 필수 값이 같은 `result`에 있는지 확인합니다. 상세 구현은 [공정 데이터 형식](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/agent_shared/process_contracts.py)과 [SKKU 슬롯 계산](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/skku/slots.py)에서 확인할 수 있습니다.
