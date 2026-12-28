# Super Agent

## 메인 PC에서 음성·텍스트 클라이언트 사용하기

이 작업본에서는 Supervisor와 SKKU만 메인 PC에서 실행합니다. CAU와 UNIST는 각각 별도 PC에서 A2A 요청을 받습니다. 두 기관의 실행 폴더는 이 작업본에 포함되어 있지 않습니다.

1. PowerShell에서 `.\demo.cmd setup`을 실행하고 생성된 `site.env`의 `KAFKA_BOOTSTRAP_SERVERS`에 공통 브로커의 `호스트:포트`를 입력합니다. 현재 메인 클라이언트 설정은 별도 인증 옵션을 지정하지 않습니다.
2. CAU와 UNIST PC에서 각각 하나의 워커를 실행합니다. 요청 토픽은 `a2a.cau_process.request`, `a2a.unist_task.request`이며 응답은 둘 다 `a2a.supervisor.reply`로 보냅니다. SKKU는 메인 PC에서 HTTP로 연결됩니다.
3. `.\demo.cmd aws check`로 브로커와 세 토픽을 확인합니다. `.\demo.cmd aws ping`의 `round_trip`은 두 워커의 응답 여부입니다. `unity_ready`는 UNIST가 보고한 트윈의 연결과 대기 상태입니다. CAU의 내부 구현은 검사하지 않습니다.
4. `.\demo.cmd aws main`을 실행하면 [작업 대화](http://127.0.0.1:9000/client)가 열립니다. [통신 대시보드](http://127.0.0.1:9000/dashboard)에서 요청과 응답을 볼 수 있습니다.

**한 번 전송할 때 한 기관만 호출합니다.** 음성 입력은 한국어 인식 결과를 글로 채웁니다. 글을 수정하고 보내기 버튼이나 Enter를 누르세요. Shift+Enter로 줄을 바꿉니다. 브라우저에 따라 음성 인식 서비스로 음성이 전송될 수 있으며 지원되지 않는 환경에서는 텍스트로 진행할 수 있습니다.

| 순서 | 기관 | 입력 예시 | 다음 단계에 사용하는 결과 |
| --- | --- | --- | --- |
| 1 | CAU | AL6061 가공 조건을 추천해 줘 | 조건 제안 |
| 2 | CAU | 표면 거칠기 Ra 0.7 µm 이하로 조정해 줘 | 같은 대화에서 조건 조정 |
| 3 | CAU | 위 제약을 만족하는 최종 조건을 골라 줘 | 이송 속도 및 스핀들 회전수 |
| 4 | SKKU | 줄 간격 5 mm로 계산해 줘 | 경로 미리보기 |
| 5 | SKKU | 간격을 3 mm로 바꿔 줘 | 최종 경로 |
| 6 | UNIST | 최종 경로를 트윈에서 실행해 줘 | 작업자 승인 후 시뮬레이션 결과 |

CAU 요청은 공통 `thread_id`를 사용합니다. 세 번째 `process_plan`에는 `operations[].parameters`에 함께 들어 있는 `feed_rate_mm_min`과 `spindle_speed_rpm`이 필요합니다. SKKU는 화면에 보이는 줄 간격과 접근 높이를 사용합니다. 예시처럼 숫자와 mm 단위를 입력하면 해당 칸에 반영되며 보내기 전에 직접 조정할 수 있습니다. 기본 시편은 `specimen_01`이고 가공 영역은 `config/unist_visit.yaml`의 설정을 따릅니다. 마지막 요청은 `unity_simulation`으로 고정됩니다.

실패 또는 취소 시 같은 단계에 머무릅니다. 새로고침해도 같은 탭에서 대화가 이어집니다. 서버가 재시작되거나 오래된 세션이 정리되면 새 대화로 시작합니다. 여섯 단계가 끝나면 **새 대화**로 다시 시작하세요.

브로커 없이 호출 순서와 실패 처리를 시험하려면 `.\.venv\Scripts\python.exe -m unittest tests.test_client`를 실행합니다.

## 대시보드에서 대화 내역 보기

[통신 대시보드](http://127.0.0.1:9000/dashboard)를 열면 오른쪽에 **대화 내역**이 표시됩니다. 창이 좁을 때는 상단의 **대화 내역** 버튼으로 열 수 있습니다. 입력은 [Client](http://127.0.0.1:9000/client)에서 보냅니다.

- 첫 질문과 시각으로 대화를 고르면 같은 대화의 질문, 기관별 답변, 주요 수치가 순서대로 표시됩니다. 취소하거나 다시 시도한 요청도 따로 표시됩니다.
- 단계 제목을 누르면 해당 작업의 통신 기록을 확인할 수 있습니다. **실시간으로 돌아가기**를 누르면 최신 작업을 따라갑니다. 대시보드에서 직접 실행한 작업은 기관별 응답 요약으로 표시됩니다.
- 대화 내역은 현재 Supervisor가 메모리에 보관하는 작업을 기준으로 합니다. 페이지를 새로고침해도 유지되며 서버를 재시작하면 초기화됩니다.

## 구성과 실행 모드

| 명령 | 메인 PC에서 시작하는 프로세스 | 접속 화면 |
| --- | --- | --- |
| `.\demo.cmd aws main` | Supervisor, SKKU | [6단계 클라이언트](http://127.0.0.1:9000/client) |
| `.\demo.cmd local` | Supervisor, SKKU | [로컬 대시보드](http://127.0.0.1:9000/dashboard) |

두 명령 모두 `--no-browser`를 붙일 수 있습니다. 종료할 때는 PowerShell에서 Ctrl+C를 누릅니다. 인자 없는 `.\demo.cmd`는 로컬 모드입니다. 로컬에서 CAU와 UNIST는 실행하지 않으며 6단계 대화에는 두 원격 워커가 필요합니다.

- [분산 구성](config/unist_visit.yaml)에서 원격 워커의 토픽과 장비 작업 범위를 지정합니다. 세 기관이 같은 Kafka 브로커에 연결되어 있어야 합니다. `aws check`와 `aws ping`은 토픽을 생성하거나 작업을 실행하지 않습니다. 종료 코드 1은 설정·브로커·토픽, 2는 원격 응답, 3은 UNIST 트윈 준비 상태를 확인하라는 뜻입니다.
- [로컬 구성](config/agents.yaml)에서 SKKU의 기능과 Twinverse MCP 주소를 설정합니다. `surface_path_planning`은 MCP 없이 계산할 수 있습니다. `robot_path_planning`, `robot_state_query`, `path_validation`에는 Twinverse MCP가 필요합니다.
- [Supervisor](src/super_agent/README.md)는 요청 ID와 응답을 대조하고 이전 단계의 결과를 다음 기관의 입력으로 변환합니다. A2A 메시지와 작업은 [Kafka 봉투](src/agent_shared/kafka_contracts.py)에 담깁니다. 경로 생성은 SKKU가, 트윈 실행과 승인은 UNIST가 담당합니다.
- [Client](src/ui/client.html)와 [대시보드](src/ui/index.html)는 Supervisor가 함께 제공합니다. 클라이언트의 입력별 호출과 대시보드의 전체 워크플로 실행은 별개입니다.

## SKKU Robot A2A 서버 실행

Supervisor와 SKKU를 따로 실행하려면 저장소 루트에서 두 터미널을 사용합니다. `demo.cmd`로 이미 실행 중인 서버와 포트가 겹치지 않게 하세요.

```powershell
.\.venv\Scripts\python.exe -m skku.app --config config/agents.yaml
.\.venv\Scripts\python.exe -m super_agent.supervisor.app --config config/agents.yaml
```

형제 디렉터리의 Twinverse MCP도 함께 실행하려면 `.\.venv\Scripts\python.exe -m super_agent.supervisor.run_stack --start-twinverse`를 사용할 수 있습니다.

## 테스트

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
node --test tests/test_live_flow.cjs
```

일반 테스트는 외부 워커나 AWS 연결 없이 실행됩니다. `KAFKA_TEST_BOOTSTRAP`을 테스트 전용 브로커로 지정하면 임시 토픽을 생성하고 정리하는 실제 Kafka 연동 시험도 실행됩니다. 운영 브로커는 사용하지 마세요.

Chrome이 설치된 PC에서 `uv run --isolated --frozen --with playwright --python 3.12 python -m tools.verify_dashboard_ui`로 두 실행 모드의 대시보드와 Client를 확인할 수 있습니다. 이 테스트는 로컬에서 독립적으로 실행됩니다.
