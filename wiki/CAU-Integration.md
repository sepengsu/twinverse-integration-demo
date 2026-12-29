# 중앙대 앱을 AWS Kafka에 연결하기

중앙대 PC에서 **기존 CAU 앱을 시작하면 Kafka 워커도 함께 시작**합니다. 메인 PC에서 채팅을 보내면 워커가 같은 앱의 `run_agent(data, supervisor)`를 호출합니다. 답변은 Kafka를 통해 메인 대시보드로 돌아옵니다.

[메인 PC 실행 안내](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/README.md) · [UNIST 연동](https://github.com/sepengsu/twinverse-integration-demo/wiki/UNIST-Integration)

## 1. 중앙대 PC에 두 파일 준비하기

| 파일 | 준비 방법 |
| --- | --- |
| [cau_connector.py](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/tools/cau_connector.py) | `jaewon-integration`의 파일을 CAU 앱에서 가져올 수 있는 폴더에 복사합니다. |
| [site.env 예시](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/tools/site.env.example) | 커넥터와 같은 폴더에 `site.env`로 저장합니다. 이미 전달받은 설정 파일이 있으면 그대로 사용합니다. |

`KAFKA_BOOTSTRAP_SERVERS`에 메인 PC와 동일한 `호스트:포트`를 입력합니다. `http://`는 붙이지 않습니다. 운영체제 환경 변수가 파일보다 우선합니다. 실제 브로커 주소와 인증 정보는 Git에 올리지 마세요.

기존 CAU 가상환경에서 커넥터가 있는 폴더를 엽니다. Windows와 Ubuntu 모두 해당 환경의 Python을 사용하세요. Ubuntu에서 명령 이름이 `python3`이면 아래 `python`을 `python3`으로 바꿉니다.

```sh
python -m pip install a2a-sdk aiokafka python-dotenv
python cau_connector.py --check
```

`--check`는 설정을 읽고 종료합니다. 이 단계에서는 Kafka에 접속하거나 CAU 함수를 호출하지 않습니다. 커넥터를 단독으로 실행해도 워커가 시작되지 않습니다.

## 2. CAU 앱에서 워커 시작하기

**아래 두 방법 중 하나만 사용하세요.** 앱의 비동기 시작 함수에서 한 번만 태스크를 만듭니다. 요청을 받을 때마다 새 워커를 만들거나 여러 서버 프로세스에서 같은 워커를 실행하면 중복 응답이 생길 수 있습니다.

### 기존 run_agent를 그대로 사용하는 경우

파일 상단에서 가져옵니다.

```python
import asyncio
from cau_connector import serve_run_agent
```

기존 앱에서 `supervisor` 객체를 만든 직후에 다음 한 줄을 추가합니다. 이 객체는 CAU 앱에서 이미 생성한 인스턴스입니다. 커넥터가 `supervisor` 모듈을 가져오거나 새 객체를 만들지 않습니다.

```python
kafka_task = asyncio.create_task(serve_run_agent(run_agent, supervisor))
```

| 요청과 응답 | 연결되는 값 |
| --- | --- |
| Kafka `thread_id` | `data["session_id"]`에 넣어 같은 대화를 이어 갑니다. |
| Kafka `constraints.goal` | 첫 질문과 후속 답변 모두 원문 그대로 `data["message"]`에 넣습니다. |
| `await run_agent(data, supervisor)`의 반환값 | `result["content"]`의 비어 있지 않은 문자열을 메인으로 보냅니다. |

자율 모드에서 메인 Supervisor LLM은 `ask_cau` 호출 여부만 결정합니다. 메인 서버는 이번 사용자 입력을 한 번만 `constraints.goal`로 보내고, 대시보드의 **요청사항**에도 같은 문장을 표시합니다. 추가 질문에 답할 때도 새로 입력한 원문만 같은 `thread_id`로 보냅니다.

커넥터는 `message`에 부품, 재질, 장비 한계, 응답 지침을 덧붙이지 않습니다. `constraints.goal`이 없거나 빈 문자열이면 중앙대 함수를 호출하지 않고 입력 오류를 반환합니다. `serve_kafka`로 연결해도 동일합니다.

이 방식에서는 `table`이나 `condition`만으로 확정값을 전달하지 않습니다. 메인이 읽어야 할 수치와 단위를 `content`에 포함하세요.

### 기존 ask 또는 start_kafka를 사용하는 경우

앱에 이미 `ask(*, thread_id, message)`가 있다면 다음과 같이 연결합니다. 동기 함수와 비동기 함수 모두 사용할 수 있습니다. 문자열과 5절의 구조화된 응답을 지원합니다.

```python
import asyncio
from cau_connector import serve_kafka

# 앱의 비동기 시작 함수 안에서 실행합니다.
kafka_task = asyncio.create_task(serve_kafka(ask))
```

이미 `start_kafka(supervisor)` 안에서 `ask`를 정의했다면 커넥터에서 가져오는 함수명만 `serve_kafka`로 바꾸고 그 함수 안에서 `await serve_kafka(ask)`를 호출합니다. 기존 `asyncio.create_task(start_kafka(supervisor))`는 유지하세요. 앱 자체의 `serve` 함수는 변경할 필요가 없습니다.

### 종료와 재시작

앱이 실행되는 동안 `kafka_task`를 보관하고 종료할 때 아래 코드를 실행합니다. 이후 CAU의 기존 리소스를 닫습니다.

```python
from contextlib import suppress

kafka_task.cancel()
with suppress(asyncio.CancelledError):
    await kafka_task
```

이제 **평소 사용하는 CAU 앱 실행 명령**으로 앱을 시작합니다. 예전 `CAU_ENTRYPOINT` 설정은 삭제해도 됩니다. 별도 HTTP 서버나 메인 PC의 모델 키는 필요하지 않습니다.

## 3. 메인 PC에서 대화 확인하기

Windows PowerShell에서 `jaewon-integration` 저장소를 엽니다. 처음 설치할 때 `.\demo.cmd setup`을 실행하고 저장소 루트의 `site.env`에 공통 브로커 주소를 입력합니다.

중앙대가 문자열로 답하면 메인 Supervisor에서 모델 설정을 활성화합니다. 기본 모델은 OpenRouter의 Claude Sonnet 5.6입니다. 기존 `site.env`에 모델을 적어 두었다면 그 값이 우선합니다. 키는 메인 PC에만 보관합니다.

```dotenv
SUPERVISOR_MODE=scenario
WORK_LLM_ENABLED=true
SUPERVISOR_AGENT_MODEL=openrouter:anthropic/claude-sonnet-5.6
SUPERVISOR_AGENT_KWARGS={"reasoning_effort":"low"}
OPENROUTER_API_KEY=<메인 PC의 OpenRouter 키>
```

모델을 켜면 대화와 중앙대 답변, 자율 작업실의 검토용 3D 이미지가 모델 제공자에게 전송될 수 있습니다. 음성 입력은 브라우저의 인식 서비스를 사용할 수 있습니다.

```powershell
.\demo.cmd aws check
.\demo.cmd aws ping
```

- `check`의 `topics_ready`가 `true`이면 요청 토픽 3개와 공통 응답 토픽을 사용할 수 있습니다.
- `ping`에서 `agents.cau_process.online`이 `true`인지 확인합니다. `round_trip`은 세 기관을 합친 결과이므로 다른 워커가 꺼져 있으면 `false`일 수 있습니다. 이 점검은 CAU의 대화 함수를 호출하지 않습니다.

### 채팅 열기

1. VS Code에서 저장소를 열고 **Ctrl+Shift+B**를 눌러 **Twinverse - 시나리오 모드**를 선택합니다. PowerShell에서는 `SUPERVISOR_MODE=scenario` 설정 후 `.\demo.cmd aws main`을 실행해도 됩니다. 두 실행 방법 중 하나만 사용하세요.
2. [대시보드](http://127.0.0.1:9000/dashboard)의 **작업 대화**에서 **CAU에 보내기**를 확인하고 “AL6061 판재의 가공 조건을 추천해 줘”를 전송합니다.
3. 중앙대의 답변이나 추가 질문이 표시되면 대화가 연결된 것입니다. **통신 기록**에서 같은 대화의 `thread_id`가 유지되는지 확인합니다. 1~3단계는 CAU, 4~5단계는 SKKU, 6단계는 UNIST가 담당합니다.

자율 작업실을 사용하려면 실행 중인 서버를 종료하고 VS Code에서 **Ctrl+Shift+B**를 눌러 **Twinverse - 실제 오토너머스 모드**를 선택하세요. PowerShell에서는 `SUPERVISOR_MODE=autonomous`와 `WORK_LLM_ENABLED=true`를 설정한 뒤 메인 서버를 다시 시작합니다.

| 증상 | 확인할 내용 |
| --- | --- |
| `supervisor` 모듈을 찾을 수 없음 | 최신 커넥터로 교체하고 CAU 앱에서 함수를 직접 넘깁니다. `python -c "import cau_connector; print(cau_connector.__file__)"`로 실제 로드되는 파일을 확인합니다. |
| 앱의 `serve` 함수와 이름이 충돌함 | 커넥터의 import와 호출을 모두 `serve_kafka`로 바꿉니다. |
| 설정 확인은 통과했지만 CAU가 오프라인임 | CAU 앱에서 워커 태스크가 실행 중인지, 두 PC의 실제 브로커 주소가 같은지 확인합니다. |
| CAU 답변은 보이지만 다음 단계로 넘어가지 않음 | 추가 질문에 답하거나 메인 PC의 모델 설정과 답변의 수치·단위를 확인합니다. |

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
| 모델 비활성화 또는 API 오류 | 새 계산을 보류합니다. 메인 설정과 모델 연결을 확인하세요. |

같은 작업에서 중앙대가 먼저 “3mm 엔드밀”을 추천하고 이후에 회전수와 이송속도만 제시해도 Supervisor는 앞선 공구 지름을 함께 사용할 수 있습니다. 사용자가 나중에 바꾼 조건을 우선하며, 소재·장비·공구가 바뀌면 이전 추천이 여전히 유효한지 판단합니다. 슬롯 폭과 공구 지름, 전체 깊이와 회당 절입은 각각 구분합니다.

Supervisor는 **회전수와 이송속도**를 같은 후보에서 선택하고, 슬롯에는 **공구 지름**도 지정합니다. 최신 구조화 응답에서 생략된 항목은 모델이 대화에서 선택해 전달합니다. 서버는 서로 다른 추천값을 자동으로 합치지 않습니다. 회당 절입 깊이(`step_down_mm`)를 생략하고 중앙대 기본값도 없으면 SKKU 기본값 0.2 mm를 사용합니다.

원문을 그대로 인용하거나 특정 표기로 다시 입력할 필요는 없습니다. 가공 조건 표에 쓰는 출처는 선택 사항입니다. 서버는 필수 수치와 장비 한도를 검사하고, 조건 변경 시 기존 검토를 무효화합니다.

`SUPERVISOR_MODE=scenario`는 중앙대 3단계 → SKKU 2단계 → UNIST 1단계 순서를 유지합니다. 중앙대 마지막 단계에서 회전수와 이송속도가 확정되지 않으면 해당 단계에서 다시 묻고 다음 답을 중앙대에 전달합니다.

## 5. 기존 구조화 응답과 Kafka 전달 방식

구조화된 응답은 `serve_kafka(ask)`로 직접 연결한 `ask`에서 반환합니다. 명시적인 질문이나 확정 조건은 텍스트 해석보다 우선합니다. 아래 예시는 중앙대 함수가 반환하는 **Python 사전**입니다.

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
| 커넥터 → 중앙대 함수 | `serve_run_agent`는 `session_id`와 `message`를 담은 사전을 전달합니다. `serve_kafka`는 `ask(thread_id=..., message=...)`를 호출합니다. |
| 중앙대 → 메인 | `a2a.supervisor.reply`에 A2A `process_plan`을 반환합니다. 커넥터가 `request_id`, `global_task_id`, `correlation_id`를 유지합니다. |
| 메인 → SKKU | 메인에서 확정한 조건을 `a2a.skku_path.request`로 [SKKU 워커](https://github.com/sepengsu/twinverse-integration-demo/wiki/SKKU-Integration)에 보냅니다. 응답은 `a2a.supervisor.reply`에서 받습니다. |

커넥터가 답변을 `process_plan.cau_report.messages`에 넣습니다. 문자열만 받으면 `operations`는 비어 있습니다. 구조화된 질문은 `cau_report.metadata.needs_input`이 참이고, 확정 조건은 `operations[0].parameters`에 들어갑니다. 중앙대에서 A2A 메시지를 직접 조립하거나 Kafka 토픽을 추가할 필요가 없습니다.

## 6. 합동 점검

- [ ] `aws ping`에서 중앙대 워커 응답을 확인합니다.
- [ ] 중앙대가 재질을 물으면 SKKU가 대기하는지, 답변 후 중앙대 요청 두 건의 `thread_id`가 같고 `request_id`가 다른지 확인합니다.
- [ ] 위의 두 후보 예시로 메인에서 우선순위를 고를 때 중앙대 요청은 한 번이고 선택 후에만 SKKU가 호출되는지 **통신 기록**에서 확인합니다.
- [ ] **가공 조건**과 G-code를 대조합니다. 전체 깊이 1 mm, 회당 0.25 mm라면 Z 깊이는 −0.25, −0.50, −0.75, −1.00 mm입니다. 홈 폭에 따라 같은 깊이에서 여러 번 지나갈 수 있습니다.

[메인 Supervisor의 원문 해석](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/super_agent/supervisor/cau_text.py) · [공정 데이터 형식](https://github.com/sepengsu/twinverse-integration-demo/blob/jaewon-integration/src/agent_shared/process_contracts.py) · [SKKU 슬롯 계산](https://github.com/sepengsu/skku-alchemist-gcode-generator/blob/main/src/skku/slots.py)
