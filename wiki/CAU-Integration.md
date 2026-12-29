# 중앙대 Supervisor를 AWS Kafka에 연결하기

**중앙대는 기존 Supervisor의 답변을 문자열 그대로 반환할 수 있습니다.** `jaewon-integration`의 메인 Supervisor LLM이 대화와 중앙대 답변 전체를 읽고 공정조건을 선택합니다. 중앙대 프롬프트에 별도 JSON 규칙이나 마지막 줄 형식을 넣을 필요가 없습니다. 기존 `answer`와 `result` 연동도 유지됩니다.

[메인 PC 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/README.md) · [커넥터 소스](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/tools/cau_connector.py) · [UNIST 연동](https://github.com/sepengsu/twinverse-integration-demo/wiki/UNIST-Integration)

## 1. 중앙대 PC에서 함수 연결

기존 Python 프로젝트에서 Supervisor 함수를 import할 수 있는 폴더에 두 파일을 둡니다. 커넥터가 Kafka 요청을 받아 함수를 직접 호출합니다. 중앙대에 HTTP 서버를 열거나 메인 PC의 모델 키를 복사할 필요가 없습니다.

| 파일 | 할 일 |
| --- | --- |
| `cau_connector.py` | [커넥터](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/tools/cau_connector.py)를 복사합니다. 같은 버전을 사용 중이면 유지합니다. |
| `site.env` | 커넥터 옆에 아래 두 항목을 설정합니다. 파일이 이미 있으면 해당 항목만 반영합니다. |

```dotenv
KAFKA_BOOTSTRAP_SERVERS=<공통 브로커 호스트>:<포트>
CAU_ENTRYPOINT=supervisor:ask
```

메인 PC와 같은 브로커 주소를 `http://` 없이 입력합니다. 운영체제 환경 변수가 파일보다 우선합니다. 실제 설정 파일은 공유하거나 Git에 올리지 마세요.

`supervisor:ask`는 `supervisor.py`의 `ask` 함수를 뜻합니다. 기존 동기 또는 비동기 함수가 `ask(thread_id=..., message=...)`를 받아 답변 문자열을 반환하면 **함수 경로만 맞추면 됩니다.** `thread_id`를 대화 식별자로 사용하세요. 추가 질문에는 사용자의 짧은 답만 `message`에 들어올 수 있습니다.

인자 이름이 다를 때만 아래처럼 변환 함수를 추가하고 `CAU_ENTRYPOINT=cau_adapter:ask`로 지정합니다. 실제 함수명과 인자명에 맞춰 조정하세요.

```python
# cau_adapter.py
from supervisor import run

def ask(*, thread_id, message):
    return run(session_id=thread_id, text=message)
```

모듈을 import하는 것만으로 대화 루프나 서버가 시작되지 않는지 확인합니다.

## 2. 중앙대 PC에서 워커 실행

기존 프로젝트의 Python 3.12 환경을 활성화한 뒤 커넥터 폴더에서 실행합니다. Ubuntu에서는 아래와 같이 실행하고, Windows에서는 `python3`을 `python`으로 바꿉니다.

```sh
python3 -m pip install a2a-sdk==1.1.2 aiokafka==0.14.0 python-dotenv==1.2.3
python3 cau_connector.py --check
python3 cau_connector.py
```

`--check`는 설정, 함수 import와 인자를 검사합니다. 브로커 연결은 워커를 실행한 뒤 메인 PC에서 확인합니다. 같은 요청 토픽을 처리하는 중앙대 워커는 하나만 실행하세요.

## 3. 메인 PC에서 자연어 해석 켜기

메인 담당자가 AWS용 `site.env`에 다음 항목을 설정합니다. 기존 브로커 설정은 유지하세요. 아래는 자율 작업실과 OpenRouter를 사용하는 예입니다.

```dotenv
SUPERVISOR_MODE=autonomous
WORK_LLM_ENABLED=true
SUPERVISOR_AGENT_MODEL=openrouter:anthropic/claude-sonnet-5.6
SUPERVISOR_AGENT_KWARGS={"reasoning_effort":"low"}
OPENROUTER_API_KEY=<메인 PC의 OpenRouter 키>
```

`SUPERVISOR_MODE`에는 대화 모드만 입력합니다. 키는 `OPENROUTER_API_KEY`에 넣고 설정 변경 후 메인 Supervisor를 다시 시작합니다. 이 모드에서는 사용자 대화와 중앙대 원문, 검토용 3D 화면이 외부 모델 제공자에게 전송될 수 있습니다.

```powershell
.\demo.cmd aws check
.\demo.cmd aws ping
.\demo.cmd aws main
```

`check`는 브로커와 토픽을, `ping`은 워커의 응답을 확인합니다. 실제 공정조건 해석은 채팅에서 확인하세요.

## 4. 문자열 응답과 추가 질문

다음은 소프트웨어 연동 시험용 대화입니다.

> **사용자**　AL6061 판재에 깊이 1 mm인 슬롯을 3개 만들어 줘. 중앙대에 조건을 물어보고 대안이 여럿이면 내가 선택하게 해 줘.
>
> **중앙대**　생산성을 우선하면 6,000 rpm과 500 mm/min, 표면 품질을 우선하면 4,500 rpm과 420 mm/min을 추천합니다. 두 경우 모두 6 mm 엔드밀에 회당 절입은 0.25 mm입니다.
>
> **메인 Supervisor**　생산성과 표면 품질 중 무엇을 우선할까요?
>
> **사용자**　표면 품질이 더 중요해. 그 조건으로 계산해 줘.

자율 작업실에서는 메인 Supervisor가 앞선 원문과 사용자 선택을 함께 읽습니다. 이 예에서는 중앙대에 다시 요청하지 않고 SKKU로 회전수 4,500 rpm, 이송속도 420 mm/min, 엔드밀 지름 6 mm, 회당 절입 깊이 0.25 mm를 보냅니다.

| 상황 | 다음 처리 |
| --- | --- |
| 중앙대가 “판재의 재질은 무엇인가요?”라고 질문 | 사용자 답을 동일한 `thread_id`와 새 `request_id`로 중앙대에 전달합니다. |
| 메인 Supervisor가 후보 선택이나 누락된 값을 질문 | 같은 채팅에서 답합니다. 기존 중앙대 답변을 다시 검토하고 조건이 정해지기 전까지 SKKU 호출을 보류합니다. |
| 단순 설명 요청 | 답변을 표시하고 계산하지 않습니다. |
| 모델 비활성화, API 오류, 인용한 수치·단위 불일치 | 원문을 표시하고 계산을 보류합니다. 메인 설정이나 해당 조건을 확인하세요. |

자연어에 숫자와 단위를 함께 쓰면 근거를 확인하기 쉽습니다. 모델이 지목한 수치와 단위는 코드가 원문 또는 사용자 답변과 대조합니다. **회전수와 이송속도**는 같은 후보에서 가져옵니다. 슬롯에는 **공구 지름**도 필요합니다. 사용자가 지정한 조건을 우선하며, 회당 절입 깊이(`step_down_mm`)를 양쪽 모두 생략하면 성균관대 Agent가 되도록 빨리 끝나게 정합니다. 전체 슬롯 깊이와 회당 절입 깊이는 구분합니다.

`SUPERVISOR_MODE=scenario`는 중앙대 3단계 → SKKU 2단계 → UNIST 1단계 순서를 유지합니다. 중앙대 마지막 단계에서 회전수와 이송속도가 확정되지 않으면 해당 단계에서 다시 묻고 다음 답을 중앙대에 전달합니다.

## 5. 기존 구조화 응답과 Kafka 전달 방식

이미 구조화된 값을 반환하는 시스템은 그대로 사용하세요. 명시적인 질문이나 확정 조건은 텍스트 해석보다 우선합니다. 아래 예시는 중앙대 함수가 반환하는 **Python 사전**입니다.

```python
# 추가 질문
return {"answer": "판재의 재질은 무엇인가요?", "result": None}
```

```python
# 조건 확정
return {
    "answer": "표면 품질을 우선한 조건입니다.",
    "result": {
        "spindle_speed_rpm": 4500,
        "feed_rate_mm_min": 420,
        "tool_diameter_mm": 6,
        "step_down_mm": 0.25,
    },
}
```

확정 값은 단위 없는 양수로 반환합니다. `None`은 JSON의 `null`에 해당합니다. 빈 사전 `{}`은 추가 질문으로 처리되지 않습니다. 구조화된 응답을 보낼 때는 사전을 문자열로 직렬화하지 마세요.

| 구간 | 전달 내용 |
| --- | --- |
| 메인 → 중앙대 | `a2a.cau_process.request`에 A2A `process_planning` 요청을 보냅니다. |
| 커넥터 → 중앙대 함수 | `thread_id`와 `message`로 호출합니다. 함수는 문자열 또는 기존 사전을 반환합니다. 별도 `progress`는 필요 없습니다. |
| 중앙대 → 메인 | `a2a.supervisor.reply`에 A2A `process_plan`을 반환합니다. 커넥터가 `request_id`, `global_task_id`, `correlation_id`를 유지합니다. |
| 메인 → SKKU | 메인에서 확정한 조건을 `a2a.skku_path.request`로 [SKKU 워커](https://github.com/sepengsu/twinverse-integration-demo/wiki/SKKU-Integration)에 보냅니다. 응답은 `a2a.supervisor.reply`에서 받습니다. |

커넥터가 답변을 `process_plan.cau_report.messages`에 넣습니다. 문자열만 받으면 `operations`는 비어 있습니다. 구조화된 질문은 `cau_report.metadata.needs_input`이 참이고, 확정 조건은 `operations[0].parameters`에 들어갑니다. 중앙대에서 A2A 메시지를 직접 조립하거나 Kafka 토픽을 추가할 필요가 없습니다.

## 6. 합동 점검

- [ ] `aws ping`에서 중앙대 워커 응답을 확인합니다.
- [ ] 중앙대가 재질을 물으면 SKKU가 대기하는지, 답변 후 중앙대 요청 두 건의 `thread_id`가 같고 `request_id`가 다른지 확인합니다.
- [ ] 위의 두 후보 예시로 메인에서 우선순위를 고를 때 중앙대 요청은 한 번이고 선택 후에만 SKKU가 호출되는지 **통신 기록**에서 확인합니다.
- [ ] **가공 조건**과 G-code를 대조합니다. 전체 깊이 1 mm, 회당 0.25 mm라면 Z 깊이는 −0.25, −0.50, −0.75, −1.00 mm입니다. 홈 폭에 따라 같은 깊이에서 여러 번 지나갈 수 있습니다.

[메인 Supervisor의 원문 해석](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/super_agent/supervisor/cau_text.py) · [공정 데이터 형식](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/agent_shared/process_contracts.py) · [SKKU 슬롯 계산](https://github.com/sepengsu/skku-alchemist-gcode-generator/blob/main/src/skku/slots.py)
