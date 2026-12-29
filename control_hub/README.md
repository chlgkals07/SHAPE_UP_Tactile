# Control Hub

OMY + LEAP + Manus 장비의 모든 프로세스를 브라우저 한 화면에서 켜고, 끄고, 상태·끊긴 곳·오류·로그를 본다.
프로세스는 tmux 가 붙들고 있어서 hub 를 재시작해도 로봇은 영향받지 않는다.

```bash
pip install -e .
control-hub serve --config config/hub.fake.yaml     # 실물 없이: http://localhost:8701
cp config/hub.example.yaml config/hub.yaml
control-hub serve --config config/hub.yaml          # 실제 장비: http://localhost:8700
tmux -L shapeup attach -t hub                       # 언제든 터미널로 보기
```

명령이 바뀌면 `config/hub.yaml` 만 고치고 화면의 "설정 다시 읽기"를 누른다.

## 모델 실행 모드 바꾸기

**모델 실행 → 모델 실행기 → ⋯ → 실행 모드**에서 고른다. 실행 중이면 먼저 실행기에서 정지하고 Hub에서 모델 실행기를 끈다. 모델 서버는 그대로 둘 수 있다.

같은 메뉴의 **청크 결합**에서 기존 Blend(기본)와 Temporal Ensembling을 고른다. 이 선택은 실행기의 `--chunk-mode`에 전달되며 팔 모터 프로파일과 독립적이다. 기존 `hub.yaml`에는 [예시 설정](config/hub.example.yaml)의 `policy.flags` 중 `chunk_blend`와 `chunk_temporal` 두 항목을 추가하고 설정을 다시 읽는다. [가중치와 비교 방법](../policy_runner/README.md#temporal-ensembling-비교)

| 모드 | 명령 전송 | 필요한 체크 항목 |
|---|---|---|
| `dry_run` (기본) | 없음 | 없음 |
| `hand` | 손 | 손 UDP 허용 |
| `arm` | 팔 | 팔 명령 허용 |
| `live` | 팔과 손 | 두 항목 모두 |

모드를 바꾸면 이전 권한 체크가 풀린다. 팔 명령을 보낼 때는 follower 단독 상태를 확인한다. 모델 실행기를 켜고 표시된 모드를 확인한 뒤 **시작**을 누른다. 선택은 해당 실행의 `--mode` 인자로 전달되며 `runner.yaml`은 변경되지 않는다.

`hand`와 `live`는 매 에피소드 **시작** 시 LEAP를 [학습 시작 자세](../policy_runner/README.md#에피소드-시작-자세)로 복귀시킨다. 기본 설정에서 관절 16개가 모두 목표 ±5° 이내로 200ms 유지돼야 추론을 시작한다. **모델 → LEAP**의 dry-run은 이 검사를 통과하지 않는다.

사용법, 현장 확인 항목, 설정 고치는 법: [`docs/data_preparation/control_hub_usage.md`](../docs/data_preparation/control_hub_usage.md)
