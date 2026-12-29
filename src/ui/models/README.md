# UNIST 갠트리 로봇

`unist-gantry.glb`는 제공받은 `[Alchemist2026_UNIST] GantryRobotArm_Platform.zip`의 Unity 장면을 웹용으로 변환한 파일입니다. 실행할 때 Unity나 원본 압축 파일을 읽지 않습니다.

- 원본 장면은 `Assets/GantryRobotArm/Scenes/GantryRobotArm.unity`입니다. 장면에서 사용한 FBX 메시와 `CAD/Fixture`의 바이스, 그립, 어댑터 OBJ를 조립하고 메시를 경량화했습니다.
- 모델 단위는 m입니다. `gantry.js`에서 mm로 변환하며 화면의 오른쪽, 위, 앞은 G-code의 Y, Z, X에 해당합니다.
- `Frame`은 갠트리, `Arm`은 로봇팔입니다. `A1`부터 `A5`까지의 축과 `ABack1`, `ABack2`의 회전 중심을 유지해야 합니다. `Collet`의 원점은 엔드밀 끝입니다.
- `Fixture`에는 Kistler 센서와 고정구가 포함됩니다. `JawL`과 `JawR`은 시편 폭에 맞춰 이동합니다. 기본 벌림은 100 mm입니다.
- 기존 SKKU 경로는 갠트리를 고정합니다. 갠트리 전환 명령(M62)이 있는 경로나 ‘UNIST 예시’에서는 앞뒤와 높이는 갠트리가, 좌우는 로봇팔이 움직입니다.
- ‘UNIST 예시’는 150 × 105 mm 시편의 고정 구멍과 갠트리 움직임을 참고용으로 보여 줍니다. 검토용 이미지와 G-code에는 예시를 적용하지 않습니다.
- 연삭 디스크와 고정 크기 시편은 제외했습니다. `scene.js`가 가공 조건에 맞춰 엔드밀과 깎을 수 있는 시편을 생성합니다.

이 화면은 G-code를 재생하는 로컬 미리보기입니다. 실장비와의 동기화, 충돌 검사, 가공 안전성 판정은 수행하지 않습니다.
