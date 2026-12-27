# UNIST 갠트리 Unity 제어 에이전트

```text
성균관대 Supervisor ── A2A (Kafka 또는 HTTP) ── UNIST Python 에이전트
                                                  ├── 작업자 콘솔
                                                  └── 127.0.0.1:9103 TCP/JSON ── Unity
```

`UNIST_TRANSPORT`는 Supervisor와 UNIST 사이의 전송 방식입니다. `UNIST_UNITY_TRANSPORT=tcp`는 UNIST PC 안의 에이전트와 Unity 사이의 연결입니다. 방문 설정에서는 TCP를 기본으로 사용합니다. 로컬 포트를 다른 PC에 공개할 필요가 없습니다.

## 한 컴퓨터에서 실행

배포본의 `UNIST_TCP_Play.zip`을 별도 폴더에 풀어 사용합니다. TCP 클라이언트는 이미 포함되어 있습니다. 원본 프로젝트는 열지 않습니다. [실행 안내](../../START_3PC.md)에 따라 공통 코드에서 먼저 `.\demo.cmd setup`을 실행합니다.

1. 저장소 폴더에서 아래 첫 번째 창을 실행합니다. 중앙대 데모와 성균관대, UNIST를 같은 PC에서 실행하는 구성입니다.
2. Unity에서 `Assets/GantryRobotArm/Scenes/GantryRobotArm.unity`를 열고 Play를 누릅니다. 클라이언트가 같은 오브젝트의 `Test_FKIK`과 `SpindleController`를 찾아 연결합니다. 씬에 직접 컴포넌트를 추가할 필요가 없습니다.
3. 같은 Windows 계정의 두 번째 창에서 작업자 콘솔을 켭니다. 연결 수가 1이고 실행기가 `unity`인지 확인합니다.
4. [대시보드](http://127.0.0.1:9000/dashboard)에서 공정조건 → 경로 → UNIST 실행을 선택합니다. 예시로 AL6061의 X −4~4 mm, Y 0~5 mm, 간격 5 mm, 접근 높이 10 mm를 지정합니다.
5. UNIST 콘솔에 표시되는 작업 번호, 원점, 좌표 범위, 이송속도와 회전수를 확인합니다. `y`는 승인, `n`은 거절, `s`는 중지입니다. 승인 대기 한도는 기본 300초입니다. 작업 중에는 콘솔을 열어 둡니다.

```powershell
# 첫 번째 창
.\demo.cmd

# 두 번째 창
.\demo.cmd operator

```

Unity 없이 통신만 시험할 때는 Play 대신 `uv run --frozen python -m unist.fake_tcp --speed 10`을 실행합니다. 자동화 시험용 `--auto-approve` 옵션은 모의 실행기 작업만 승인합니다. 실제 Unity와 모의 실행기를 동시에 켜면 작업이 거절됩니다.

## 기관별 PC에서 실행

세 PC의 site.env에 같은 Kafka 주소를 입력하고 `.\demo.cmd aws check`를 실행합니다. PC 2는 `.\demo.cmd aws cau`, PC 3은 아래 명령을 각각 별도 창에서 실행하고 PC 3에서 Unity 사본을 Play합니다. PC 1은 `.\demo.cmd aws ping` 통과 후 `.\demo.cmd aws main`을 실행합니다.

```powershell
.\demo.cmd aws unist
.\demo.cmd operator

```

- 현재 상태만 조회하려면 `uv run --frozen python -m unist.operator --status`를 사용합니다.
- 첫 승인 시 현재 공구 끝점(TCP)을 원점으로 고정합니다. 이후 작업도 같은 원점에서 계산합니다. 원점을 옮기려면 대기 중에 `uv run --frozen python -m unist.operator --reset-origin`을 실행하고 다음 작업을 승인하기 전에 위치를 확인합니다. 연결을 새로 맺으면 원점도 초기화됩니다.
- 포트를 바꾸려면 에이전트와 작업자 콘솔, Unity를 실행하는 환경 모두에 `UNIST_UNITY_TCP_PORT`를 같은 값으로 지정합니다. Unity는 Python의 `site.env` 파일을 직접 읽지 않습니다.
- TCP 모드는 Unity 시뮬레이션만 지원합니다. 실제 장비 실행은 `UNIST_ALLOW_MACHINE_RUN` 값과 무관하게 차단합니다. 충돌이나 절삭 여부는 이 통신 시험으로 확인할 수 없습니다.

## 제어 순서와 JSON

[agent_adapter.py](agent_adapter.py)가 T3 요청의 ID와 장비 한계, 수직 공구 방향, 작업 영역을 확인합니다. [controller.py](controller.py)가 원점 기준 좌표를 로봇 좌표로 변환하고 2 mm 이하 간격의 도달 검사를 요청합니다. 승인이 끝나면 현재 자세를 다시 확인하고 구간마다 이동 전 검사와 실제 함수 호출을 수행합니다. [unity_tcp.py](unity_tcp.py)는 TCP 연결, 작업자 요청과 응답 번호를 관리합니다.

한 메시지는 **4바이트의 빅엔디언 본문 길이와 UTF-8 JSON 객체**로 구성합니다. 본문 상한은 65,536바이트입니다. [tcp_protocol.py](tcp_protocol.py)의 `encode`와 `receive`를 사용합니다. 연결할 때 Unity는 아래 형식으로 자신을 등록합니다. 세션 토큰은 에이전트가 시작할 때 사용자 홈의 `.unist-twin/session-9103.json`에 만들고 정상 종료할 때 지웁니다. 토큰을 Kafka로 보내지 않습니다.

```json
{"v":1,"role":"unity","executor":"unity","scene":"GantryRobotArm","token":"<local session token>"}
```

외부 에이전트가 요청을 한 번에 한 개씩 보냅니다. Unity는 같은 정수 `id`, 성공 여부 `ok`, 상태와 함수별 반환값을 응답합니다. 아래는 이동 전 도달 검사 예시입니다.

```json
{"id":2,"op":"evaluate","target":[765.4,0,-486.447],"direction":[0,0,-1]}
```

| op | 입력 매개변수 | Unity가 실행하는 함수 또는 조회 |
| --- | --- | --- |
| `state` | 없음 | 현재 TCP·갠트리 좌표, 모터각, 남은 점 수, 일시정지, 스핀들 상태 |
| `evaluate` | `target` 절대 좌표(mm), `direction` 단위벡터 | `EvaluateRobotTarget` |
| `dry_run` | `delta` 증분(mm), `samples` 검사 횟수 | `DryRunLinearDelta` |
| `spindle` | `rpm` 회전수 | `CommandStartSpindle` |
| `move` | `target`, `direction`, `gantry` 위치(mm), `feed` 이송속도(mm/min) | `MoveCoordinatedTo` |
| `stop` | 없음 | 에이전트가 시작한 `StopQueuedMotion` 및 `CommandStopSpindle` 호출 |

통신 스레드는 프레임을 송수신하고 Unity 메인 스레드가 허용된 함수만 호출합니다. 접속이 끊기면 클라이언트가 자신이 시작한 이동과 스핀들을 정지합니다. 에이전트는 응답 번호 불일치나 시간 초과를 실패로 기록하고 명령을 재전송하지 않습니다. 연결이 돌아와도 새 작업과 새 승인이 필요합니다. 정지 응답을 받지 못한 경우 현장에서 상태를 확인합니다.

## 테스트와 기존 연결

```powershell
uv run --frozen python -m unittest tests.test_unist_tcp -v
```

이전 HTTP 대역이 필요한 경우에만 `UNIST_UNITY_TRANSPORT=http`를 사용합니다. [A2AUnistBridge.cs](unity/A2AUnistBridge.cs)와 [fake_unity.py](fake_unity.py)가 이 모드를 사용합니다. TCP 모드에서는 `/bridge/job`과 `/bridge/report`를 열지 않습니다.

## Twinverse 장면의 로컬 시연

[`unity/A2APathPreview.cs`](unity/A2APathPreview.cs)는 Twinverse Unity 장면에서 경로 명령을 확인하고 로컬 시뮬레이션을 재생하는 브리지입니다. 위의 UNIST Agent와는 따로 동작합니다.

### 브리지가 하는 일

```text
SKKU 경로 발행 → Twinverse MQTT/Unity 장면
Supervisor(:9000) → Unity 작업 전달 → A2APathPreview.cs
Supervisor(:9000) ← 작업별 명령 승인·경유점·재생 결과
```

1. Unity가 Supervisor의 `/dashboard/api/unity/job`을 주기적으로 조회합니다.
2. 이번 작업에 대해 발행된 MQTT 명령 ID가 Unity에서 **정확히** 승인됐는지 확인합니다. 이전 작업의 누적 명령 수로 대체하지 않습니다.
3. Unity가 가진 실제 경유점 네 개를 확인한 뒤 로컬 타깃 로봇을 재생합니다.
4. `/dashboard/api/unity/report`에 승인·진행률·완료 또는 실패를 보고합니다.

재생 결과는 `joint_waypoint_simulation`(관절 재생) 또는 `tcp_path_preview`(TCP 경로 표시)로 구분됩니다. 실물 로봇 제어, 작업물 집기, 충돌 검사는 포함되지 않습니다.

### Unity 프로젝트에 적용

Twinverse UnityRuntime이 설치된 Unity 프로젝트의 `Assets` 아래에 [`unity/A2APathPreview.cs`](unity/A2APathPreview.cs)를 복사합니다. `SKKU_RobotRoom` 장면과 `SceneAuthorityController`, `TwinObjectBinding`, `UrdfRobotTwinAdapter`가 필요합니다. Supervisor와 Twinverse를 먼저 실행한 뒤 Unity에서 장면을 **Play**합니다. 브리지는 Play 시작 시 자동으로 생성됩니다.

대시보드 상단에 **Unity 연결됨**이 보이는지 확인한 뒤 로봇 경로 작업의 **Unity에서 경로 확인·재생**을 선택합니다. 승인된 명령 5/5, 계획·Unity 경유점 4/4, 재생 100%가 보이면 해당 작업의 로컬 시연이 끝난 것입니다. 세부 순서와 현재 시연 환경의 Twinverse 래퍼는 [대시보드 문서](../../docs/dashboard.md)의 **Unity 승인과 로컬 시뮬레이션** 절에 있습니다.

### PC 분리 범위

이 스크립트의 Supervisor 주소는 `http://127.0.0.1:9000`으로 고정되어 있고, Supervisor의 Unity 전용 API는 로컬 요청만 허용합니다. **이 시연을 다른 PC로 나누는 구성은 지원하지 않습니다.** PC를 분리할 때는 브리지 주소를 설정 가능하게 만들고, Unity 보고용 인증과 네트워크 접근 정책을 함께 설계해야 합니다.

### 파일과 검증

| 위치 | 역할 |
| --- | --- |
| [`unity/A2APathPreview.cs`](unity/A2APathPreview.cs) | 작업 조회, 명령 승인 확인, 경로 재생, 결과 보고 |
| [`../super_agent/supervisor/unity_preview.py`](../super_agent/supervisor/unity_preview.py) | Supervisor의 작업 대기열과 보고 검증 |
| [`../../docs/dashboard.md`](../../docs/dashboard.md) | Unity 시연 절차와 제한사항 |

Python 측 보고 검증은 저장소 최상위 폴더에서 `uv run python -m unittest discover -s tests -p test_unity_preview.py -v`로 확인합니다. 이 테스트는 Unity Editor의 실제 Play 동작을 대체하지 않습니다.
