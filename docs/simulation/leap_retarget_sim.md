# LEAP 리타게팅 시뮬레이션 (MuJoCo, 오프라인)

가짜 사람 손 → **실제 텔레옵 리타게터**(`ManusLeapRetargeter`, `leap_manus`가 쓰는 것) → MuJoCo LEAP Hand.
하드웨어, ROS, 글러브 없이 돌아간다. 목적은 텔레옵이 안 될 때 원인을 층으로 나누는 것이다.

| 층 | 입력 | 잘 되면 | 안 되면 |
|---|---|---|---|
| ② 리타게팅 알고리즘 | 완벽한 가짜 손 (`--gap-mm 0`, 핀치에서 손끝이 정확히 닿음) | 알고리즘은 정상 | **코드/설계 문제** |
| ③ 글러브처럼 틀린 입력 | 가짜 손 + 핀치 간격 (`--gap-mm 13`, Manus는 실제로 10~35 mm로 잰다) | 글러브 오차에 강함 | 글러브 오차를 따로 다뤄야 함 |
| ① 로봇 모델 | (다음 단계) 같은 관절각을 시뮬과 실물에 | URDF·영점이 맞음 | 영점/URDF 문제 |

시뮬의 FK는 IK가 쓰는 `leap_teleop.kinematics`와 같다 (같은 URDF, 테스트에서 1e-9 m 이내로 확인).

## 실행

```bash
cd user_pc
pip install -e ".[sim]"            # mujoco, imageio, imageio-ffmpeg
MUJOCO_GL=egl python3 -m leap_teleop.sim.run                    # 동작 8개 × 방법 3개, 영상 + 지표
MUJOCO_GL=egl python3 -m leap_teleop.sim.run --gestures pinch_index --methods ik
python3 -m leap_teleop.sim.run --no-video --gap-mm 13            # 지표만 (MuJoCo 없어도 됨)
```

- 처음 실행할 때 LEAP 메시(약 9 MB)를 dex-urdf `f5e7132`에서 `user_pc/assets/meshes/`로 받는다 (gitignore).
- 화면이 없는 PC·클라우드는 `MUJOCO_GL=egl` (EGL 없으면 `osmesa`). 화면 있는 PC는 생략해도 된다.
- 결과: `user_pc/sim_out/<동작>__<방법>__gap<mm>.mp4`, `metrics_gap<mm>.json`.

영상은 세 칸이다: **사람 손**(리타게터의 scale만큼 키워 LEAP 검지 MCP에 맞춰 그림) | **LEAP 손바닥 쪽** (노란 공 = 엄지 끝 IK 목표, 주황 = IP 목표) | **LEAP 옆**.

## 구성

| 파일 | 하는 일 |
|---|---|
| `src/leap_teleop/sim/human_hand.py` | 가짜 사람 손. Manus 스켈레톤 템플릿(11/17 녹화 편 손)에 관절을 얹은 FK. `HumanHand`(각도 20 + 키포인트 8)를 Manus 소스와 같은 형식으로 낸다. 동작 정의와 궤적 |
| `src/leap_teleop/sim/run.py` | 캘리브레이션(`calibrate_manus`와 같은 순서) → 리타게터 → 50 Hz 루프 → 지표, 영상 |
| `src/leap_teleop/sim/assets.py` | 메시 받기, URDF → MuJoCo 모델 |
| `tests/test_sim.py` | 핀치가 정확히 닿는지, 좌표계 불변성, MuJoCo FK = 우리 FK |

### 가짜 사람 손
- 손가락: 벌림(손바닥 법선 축) + 굽힘 3개(한 측면 축). 엄지: CMC 맞섬 + CMC 벌림 + MCP + IP.
- 각도 20개는 `HUMAN_ANGLE_NAMES` 순서, 편 손 = 0. 리타게터는 편 손/주먹 캘리브레이션 대비 비율만 쓰므로 Manus 절대값과 달라도 된다.
- 접촉 동작은 엄지 4관절을 풀어 엄지 끝을 목표에 **정확히** 놓는다. `--gap-mm`은 엄지를 끝마디 방향으로 그만큼 물린다.
- 키포인트는 임의의 손목 자세(`GLOVE_FRAME`)로 돌려서 넣는다. 리타게터는 손목 자세와 무관해야 한다.

### 동작

| 이름 | 내용 | 지표 대상 |
|---|---|---|
| `open` | 편 손 | — |
| `fist` | 주먹 | — |
| `pinch_index` / `pinch_middle` / `pinch_ring` | 엄지 끝 = 그 손가락 끝 | 엄지 끝 ↔ 손가락 끝 |
| `tripod` | 엄지 끝 = 검지·중지 끝 가운데 | 엄지 끝 ↔ 두 끝 가운데 |
| `key_pinch` | 손가락 말고 엄지 끝을 검지 가운데 마디 옆면에 | 엄지 끝 ↔ 검지 가운데 마디 |
| `power` | 원통 쥐기 (엄지는 고정 각도) | — |

궤적: 편 손 0.1 s → 1.0 s 동안 동작으로 → 0.8 s 유지 → 1.0 s 동안 편 손으로 (smoothstep).

### 방법

| 이름 | 내용 |
|---|---|
| `affine` | `--thumb affine` |
| `ik` | `--thumb ik`, `config/manus_leap.yaml` 그대로 (핀치 블렌딩 포함) |
| `ik_noblend` | `--thumb ik`, 핀치 블렌딩 끔 (12/01 이전) |

새 리타게터(예: hybrid)는 `run.make_retargeter`에 이름을 하나 더하면 같은 표에 들어간다.

### 지표 (`metrics_gap*.json`)

| 항목 | 뜻 |
|---|---|
| `human_gap_mm` | 가짜 손에서 엄지 끝 ↔ 목표 (0이면 완벽한 입력) |
| `leap_gap_mm` | 유지 구간에서 LEAP 엄지 끝 ↔ 같은 목표 (URDF FK) |
| `ik_tip_residual_mm` | LEAP 엄지 끝 ↔ IK 목표. **작은데 `leap_gap_mm`이 크면 목표가 틀린 것(설계)**, 크면 솔버가 못 닿은 것(작업공간·한계·국소해) |
| `thumb_deg`, `index_deg` | 유지 구간 LEAP 관절각 |
| `at_limit` | 엄지 관절 중 URDF 한계에 붙은 것 |
| `max_jump_deg` | 한 틱 최대 관절 변화 |

## 한계
- 운동학만 본다 (qpos를 직접 넣음). 충돌·접촉력·물체는 아직 없다. 자기충돌로 실물에서 불가능한 자세도 그대로 그려진다.
- 가짜 손은 Manus 템플릿 손이다. 사람마다 다른 손 크기·모양은 반영하지 않는다.
- 끝–끝(`*_tip_head`) 기준이다. 패드 접촉, Paxini 모듈은 아직 없다.
