# LEAP 리타게팅 테스트 공간 (MuJoCo)

사람 손을 움직이면 **실제 텔레옵 리타게터**(`ManusLeapRetargeter`, `leap_manus`가 쓰는 것)가 LEAP Hand를 움직이는 MuJoCo 장면.
하드웨어·ROS·글러브 없이 돌아간다. 두 가지로 쓴다.

- **대화형** (`leap_teleop.sim.viewer`): MuJoCo 뷰어에서 사람 손을 슬라이더/키로 움직이며 LEAP가 어떻게 따라오는지 본다. 발표 데모도 이걸로.
- **배치** (`leap_teleop.sim.run`): 정해진 동작 × 방법을 돌려 영상과 지표 표를 만든다. 리타게터를 바꿀 때 회귀 비교용.

목적은 원인 나누기다. **사람 손 입력이 완벽한데도 LEAP가 못 따라가면 리타게터(코드) 문제**, 완벽한 입력에선 되는데 글러브처럼 틀린 입력(`--gap-mm`)에서 무너지면 글러브·캘리브레이션 문제다.

## 실행

```bash
cd user_pc
pip install -e ".[sim]"                                   # mujoco, imageio, imageio-ffmpeg
python3 -m leap_teleop.sim.viewer                          # 대화형 (화면 있는 PC)
MUJOCO_GL=egl python3 -m leap_teleop.sim.run               # 배치: 동작 8 × 방법 3, 영상 + 지표
python3 -m leap_teleop.sim.run --no-video --gap-mm 13      # 지표만, 글러브처럼 13 mm 틀린 핀치
```

처음 실행할 때 LEAP 메시(약 9 MB)를 dex-urdf `f5e7132`에서 `user_pc/assets/meshes/`로 받는다 (gitignore). 화면 없는 PC는 `MUJOCO_GL=egl`.

### 뷰어 조작

| 입력 | 동작 |
|---|---|
| 오른쪽 패널 Control의 `human/*` 슬라이더 | 사람 손 관절 (엄지 opp/abd/mcp/ip, 손가락 spread/mcp/pip/dip) |
| `1`~`8` | 동작으로 1초 동안 이동: 편 손, 주먹, 검지·중지·약지 핀치, tripod, key pinch, power |
| `M` | 리타게터 바꾸기: affine → ik → ik_noblend → contact → dexpilot → dexpilot_cal → keyframe → gp_affine → gp_dexpilot → gp_affine_nomid → precontact → cik_warm → cik_cold → cik_warm_lam |
| `G` | 글러브식 핀치 간격 0 ↔ 13 mm |
| 마우스 드래그 / 휠 | 카메라 회전 / 확대 |

`leap/*` 슬라이더는 리타게터가 20 ms마다 덮어쓴다. 왼쪽 위 글: 방법, 엄지–검지 끝 간격, 엄지 접촉(손가락, 힘, 패드 각도), 엄지 명령/실제 각도. 노란 공 = 엄지 끝 IK 목표, 주황 = IP 목표.

## 구조

```text
leap_teleop/sim/
  assets.py      LEAP 메시 받기 (dex-urdf 커밋 고정), URDF → MuJoCo 문자열
  human_hand.py  사람 손: Manus 템플릿 골격(11/17 녹화), Python FK, 동작 정의, 접촉 동작 풀이
  scene.py       장면 하나: LEAP(액추에이터 + 충돌) + 사람 손(실제 크기, 충돌 없음) + 바닥·조명·카메라
  session.py     텔레옵 루프 (뷰어와 배치가 공유): 사람 손 → HumanHand → 리타게터 → LEAP 명령 → 물리
  viewer.py      대화형 뷰어 (launch_passive, 키 입력, 목표 표시, 상태 글)
  run.py         배치: 동작 × 방법 → 영상 + metrics_*_gap*_sq*.json (--squeeze-mm)
  squeeze.py     닿기 → 더 쥐기 → 풀기: 접촉력이 운영자를 따라가는지
  squeeze_video.py  같은 프로토콜의 영상 (taxel 클로즈업 + 그래프)
  sequence.py    동작 연속 시퀀스: 속도·핀치·간격 충실도·지연·경로 의존
```

한 틱의 흐름 (`TeleopSession.step`, 물리 2 ms):

1. 사람 손: `human/*` 액추에이터의 ctrl(슬라이더나 동작 애니메이션)을 관절 qpos에 그대로 넣는다 (운동학, 물리 영향 없음).
2. 20 ms마다 (50 Hz, `leap_manus`와 같음): 사람 손의 MuJoCo site 8개 = 키포인트, 관절각 20개 = 글러브 각도로 `HumanHand`를 만들고 `ManusLeapRetargeter`에 넣는다. 결과(도)를 LEAP 액추에이터 ctrl(rad)로.
3. `mj_step`: LEAP는 위치 액추에이터(kp 3, kv 0.08, 토크 ±0.95 N·m = URDF effort)로 움직이고 URDF 충돌 형상끼리 부딪힌다.

캘리브레이션은 `tools/calibrate_manus.py`와 같은 순서(편 손·주먹 → scale, 편 손 오프셋)로 가짜 손에서 한다. 가짜 손이 Manus 템플릿 손이라 scale이 실제 글러브와 같은 1.536이 나온다.

### 장면

- 좌표 = LEAP URDF: x = 손바닥 법선(손바닥 쪽 +), y = across(검지·엄지 쪽 +), z = 손가락 방향. 중력은 기본 끔(`--gravity`).
- 사람 손은 **실제 크기**로 LEAP 옆(y −0.20 m)에 같은 손바닥 방향으로 놓는다. 충돌하지 않는다.
- LEAP 손바닥(`palm_lower`)은 world에 고정이라 MuJoCo가 부모–자식 충돌을 자동으로 거르지 않는다. 손바닥 ↔ MCP 링크(`mcp_joint*`, `thumb_temp_base`)는 직접 제외했다. 안 하면 URDF 박스가 MCP 관절을 0°에 잠근다.
- 카메라: `front`(두 손), `leap_palm`, `leap_side`, `leap_top`.

### 사람 손

- 손가락: 벌림(손바닥 법선 축) + 굽힘 3개(한 측면 축). 엄지: CMC 맞섬 + CMC 벌림 + MCP + IP. 편 손 = 0.
- 골격(마디 위치·길이)은 Manus 스켈레톤 그대로다. 보이는 모양은 캡슐이다 (아래 "손 모델").
- 접촉 동작은 엄지 4관절을 풀어 엄지 끝을 목표에 **정확히** 놓는다. `--gap-mm`/`G`는 엄지를 끝마디 방향으로 그만큼 물린다 (Manus는 실제로 맞댄 핀치를 10~35 mm로 잰다).
- MuJoCo 사람 손 FK = Python FK (테스트에서 1e-9 m 이내).

### 동작

| 이름 | 내용 | 지표 대상 손가락 |
|---|---|---|
| `open`, `fist` | 편 손, 주먹 | — |
| `pinch_index` / `pinch_middle` / `pinch_ring` | 엄지 끝 = 그 손가락 끝 | 그 손가락 |
| `tripod` | 엄지 끝 = 검지·중지 끝 가운데 | 검지 |
| `key_pinch` | 엄지 끝 = 검지 가운데 마디 옆면 | 검지 |
| `power` | 원통 쥐기 | — |

### 지표 (`metrics_gap*.json`, 유지 구간 끝)

| 항목 | 뜻 |
|---|---|
| `tip_gap_mm` | 실제 LEAP 자세에서 엄지 끝 ↔ 대상 손가락 끝 |
| `contact`, `contact_force_n` | LEAP 엄지 끝마디들이 대상 손가락 끝마디들과 닿았나, 접촉력 합 |
| `pad_angle_deg` | 엄지가 미는 방향과 대상 손가락 **패드 방향**의 각도. 0° = 패드 정면, 90° = 옆면. 손끝 촉각 센서를 쓰려면 작아야 한다 |
| `max_penetration_mm` | 가장 깊은 충돌 침투 |
| `blocked_deg` | 명령과 실제 관절의 최대 차 (충돌·토크 한계로 막힌 양) |
| `thumb_cmd_deg`, `thumb_actual_deg` | 엄지 12~15번 명령 / 실제 |
| `max_jump_deg` | 한 틱 최대 명령 변화 |

## 실제 장갑 녹화 재생 (`glove_replay`)

가짜 손 대신 **실제 Manus 녹화**를 넣어 여러 방법을 같은 입력으로 비교한다. LEAP, ROS, 장갑이 없어도 된다.

```bash
cd user_pc
PYTHONPATH=src python3 -m leap_teleop.sim.glove_recording ~/shapeup_manus          # 녹화 점검
MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.glove_replay ~/shapeup_manus --out sim_out/glove
# 보정용과 채점용 녹화를 나눌 때 (권장)
... glove_replay 채점할_녹화들 --calib-from 보정할_녹화들
```

- **입력**: `capture.py`의 take 폴더, sqlite3 rosbag2, 녹화기 에피소드(`glove.npz`), JSONL. 폴더를 주면 안의 녹화를 모두 찾는다.
  `glove_recording ... --out`은 JSONL로 바꾼다 (`face_replay`도 읽는다). mcap은 읽지 않는다.
- **출력**: `summary.md`(비교표), `metrics.json`(핀치별 결과 포함), 녹화마다 나란히 보는 `.mp4`. 열 설명은 `glove_replay.py` 맨 위에 있다.
- **보정**: `--calibration` → take에 복사된 `manus_calibration.yaml` → 녹화에서 고른 편 손/주먹 순서로 쓴다.
  핀치 자세는 D01, D03, D04, D05 take에서 고르고, 없으면 전체 녹화에서 찾는다.
- **실물과 같게 한 것**: 50 Hz, 관절 범위, 120°/s 속도 제한 (`--no-slew`로 끈다).
- **영상**: GPU 렌더링이 없으면 느리다. `--no-video`, `--span 시작 끝`으로 줄인다.

주의
- 장갑은 실제 접촉을 모른다. "핀치"는 장갑이 잰 손끝 거리가 보정 핀치 거리 + 6 mm 안인 구간이다.
- 채점하는 녹화로 보정하면 GP·keyframe 계열이 유리해진다. 이때 표에 `in-sample` 경고가 붙는다.
- `fist MCP span` 경고가 뜨면 주먹이 제대로 녹화되지 않은 것이다. 손가락 명령이 과장되므로 그 결과로 방법을 고르지 않는다.
- 접촉력은 시뮬 게인(kp 3)에 따른 값이라 실물 힘으로 읽지 않는다.

## 방법 추가

`session.make_retargeter`에 이름을 하나 더한다. `Reading -> ndarray(16)`이면 무엇이든 된다. 뷰어의 `M`과 배치 표에 바로 들어간다.

## 우리 손 (LEAP V7, `--hand v7`)

`LEAP_V7_COMPLETE.step`(레포 루트, Git LFS)에서 만든 URDF: `user_pc/assets/leap_v7/leap_v7_right.urdf`.

```bash
pip install gmsh scipy trimesh fast-simplification      # 다시 만들 때만
python3 -m leap_teleop.sim.build_leap_v7 --step ../LEAP_V7_COMPLETE.step
python3 -m leap_teleop.sim.viewer --hand v7
```

- **기구학 = dex-urdf, 단 관절 3·7·11(DIP → 손끝)만 +4 mm.** CAD의 원위 모터가 `plus4mm` 버전이고, 정합해 보니 손끝 혼이 URDF보다 4.2 ± 0.3 mm 바깥에 있다. 엄지는 URDF와 0.3 mm 안에서 같다.
- CAD → URDF: 축은 90° 순열(CAD x = 손가락 = URDF z, CAD −z = 손바닥 쪽 = URDF x), 평행이동은 원본 부품(손바닥, MCP, PIP 모터)으로 맞춤. 원본 부품 잔차 중앙값 1.06 mm(메시 해상도 수준).
- `*_tip_head`(IK가 쓰는 손끝 점)는 새 손끝 끝으로: 손가락 +1.6 mm, 엄지 +2.3 mm(같은 중심선 위).
- 충돌: 안 바뀐 링크는 dex-urdf 박스, 바뀐 링크(dip*, fingertip*, thumb_fingertip)는 CAD 부품별 볼록 껍질. 센서는 `<손가락>_tip_sensor`, `<손가락>_pad_sensor`.
- **Paxini** (`sensors.json`, rig.yaml의 places 이름): 손끝 = DP-S2015-Elite 52점(손가락 `fingertip*`, 엄지 `thumb_fingertip`), 패드 = IP-S1610-Elite 25점(손가락 `dip*` = 가운데 마디, **엄지는 끝마디 `thumb_fingertip`**). 벤더 taxel 좌표를 CAD 센서에 올려 링크 좌표로 저장. CAD 센서 표면과의 거리 중앙값 1.1 mm. 패드 센서의 긴 변(16 mm)은 손가락을 가로지르는데, 벤더 y의 부호(어느 쪽이 1번 taxel인지)는 CAD로 알 수 없어서 엄지 쪽(+y)으로 가정했다.
- 시뮬은 V7 손을 움직이지만 리타게터의 IK는 지금 텔레옵처럼 dex-urdf 기구학을 쓴다. 실물도 그렇다(= 손끝 4 mm 차이를 IK가 모른다).

## 실험 방법 `contact` (엄지–검지 접촉 IK, 12/08)

`retarget/contact_ik.py` — production `leap_manus`는 그대로 두고 시뮬에서만 쓰는 새 방법.
`--methods contact`, 뷰어 `M` 키로 고른다. `--hand v7`이면 V7 기구학으로 푼다.

- **게이트** `w = ramp(d: 70→20 mm) · ramp(r: 0.45→0.25)`, `r = d / |검지 끝 − 검지 MCP|`.
  가짜 손 기준 r은 pinch 0, tripod 0.2, power 0.57, key 0.7, fist 0.9라서 fist·power·key는 affine 그대로.
- **w > 0**: 엄지 12–15 + 검지 1–3을 같이 푼다.
  - 상대 벡터: 사람 엄지←검지 방향 u, 거리 g(d), d ≤ 10 mm면 6 mm 누름.
  - 센서면 향하기 hinge: 두 tip 센서의 −x 면 사이 각이 60°를 넘을 때만 벌점.
  - 자연스러운 관절 박스(검지 DIP ≥ 15°), 진입할 때 pinch seed 1개 추가.
- **관절 블렌드** `q = q_aff + w (q* − q_aff)`: w에 대해 연속이라 모드 경계에서 점프가 없다.
- **목표점은 Paxini tip 센서 taxel 중심.** tip_head(손가락 중심선)를 맞추면 손가락이 서로 파고드는 목표가 되고,
  실제로는 모서리부터 부딪힌다. 처음 시도에서 패드 각 90°가 나왔다.
- **V7 엄지의 한계** (MuJoCo 무작위 탐색): 두 tip 센서 면이 평행하게 마주 보는 자세는 자연 범위에 없다.
  최선이 28°이고, 그것도 관절 15 = −58°일 때다. 그래서 평행이 아니라 hinge로 둔다.
  그 결과 엄지 끝마디가 −30°(과신전 한계)에 붙는다.

결과 (가짜 손, V7, 유지 구간 끝, tip 센서 Fz N / 명령 점프 최대 deg):

| 동작 | gap | affine 엄지/검지 | ik 엄지/검지 | **contact 엄지/검지** | 점프 ik → contact |
|---|---|---|---|---|---|
| pinch_index | 0 | 0 / 0 | 0.7 / 3.0 | **1.8 / 1.8** | 53 → 18 |
| tripod | 0 | 0 / 0 | 0 / 0 | **1.7 / 1.6** | 53 → 16 |
| pinch_index | 13 mm | 0 / 0 | 0.2 / 0.3 | 1.0 / 0 | 53 → 15 |
| tripod | 13 mm | 0 / 0 | 0 / 0 | 0 / 0 | 53 → 8 |
| fist | 0 | 10.0 / 6.5 | 0 / 13.8 | 10.0 / 6.6 (= affine) | 53 → 20 |
| power | 0 | 0 / 0 | 0.7 / 0 | 0 / 0 (= affine) | 53 → 5 |

남은 것:

- 글러브 오차 13 mm에서는 검지 센서에 하중이 안 걸린다.
- middle/ring pinch는 HumanHand에 middle_tip/ring_tip 키포인트가 없어서 아직 안 된다.
- key pinch(옆 집기)는 다른 목표(검지 옆면)가 필요하다.

## 방법 비교: 부드러움 · 핀치 (12/08)

지표: `thumb_peak_dps`(LEAP 엄지 명령의 최대 속도), `human_thumb_peak_dps`(사람 엄지 각도의 최대 속도),
`thumb_travel_deg`(엄지 관절 이동량 합). 다가가기 · 유지 · 놓기 전체 구간이다.

### 추가한 방법

- **`dexpilot`** (`retarget/dexpilot.py`): dex-retargeting 0.5.0의 DexPilot을 numpy/scipy로 한 줄씩 옮겼다.
  LEAP 공식 설정(`leap_hand_right_dexpilot.yml`)과 같은 값이다: scale 1.6, low-pass 0.2, η1 1e-4, 3/5 cm 히스테리시스.
  - 원본 패키지는 torch·pinocchio·nlopt가 필요하고 Python 3.13에서 설치되지 않는다.
  - 중지·약지 끝은 `HumanHand.nodes`의 `Middle/TIP`·`Ring/TIP`에서 읽는다. Manus 노드가 보내는 값이고, 시뮬도 채운다.
- **`keyframe`** (`retarget/keyframe.py`): IK는 오프라인에서만 돈다.
  - 캘리브레이션 자세 8개마다 로봇 자세를 미리 정한다.
    - 핀치: contact IK로 엄지 tip 센서를 그 손가락 tip 센서에 누른다. seed 40개.
    - fist/power/key: 손가락은 affine, 엄지는 DexPilot(대립된 엄지).
  - 실시간: `q = affine + Σ w_k (q_k − a_k)`, `w_k ∝ 1/|f − f_k|^1.5` (IDW).
    `f` = 엄지 각도 4개 + 손가락별 평균 굽힘 4개.
  - 키프레임에서는 정확하고, 그 사이는 볼록 결합이라 되돌아가는 움직임이 없다.
  - 글러브 오차는 키프레임 녹화에 이미 들어 있어서 흡수된다.

### 결과 (V7, 엄지 tip / 손가락 tip Fz N, 엄지 최대 속도 deg/s, 괄호는 사람)

| 동작 | ik (현재) | contact | dexpilot | **keyframe** |
|---|---|---|---|---|
| pinch_index | 0.7 / 3.0 · 537 (39) | 1.8 / 1.8 · 879 | 0 / 3.6 · 88 | **2.0 / 2.0 · 205** |
| pinch_middle | 0 / 0 · 121 (65) | 0 / 0 | 0 / 1.3 · 99 | **1.6 / 1.5 · 220** |
| pinch_ring | 0 / 0 · 248 (104) | 0 / 0 | 0 / 0 · 130 | **4.9 / 8.7 · 267** |
| tripod | 0 / 0 · 343 (53) | 1.7 / 1.6 · 798 | 0 / 0.5 · 93 | **1.9 / 2.3 · 249** |
| pinch_index, 글러브 오차 13 mm | 0.2 / 0.3 · 317 | 1.0 / 0 · 796 | 0 / 3.7 · 88 | **1.9 / 2.1 · 227** |
| fist | 0 / 29 · 950 (68) | 10 / 22 · 1024 | 0 / 1.3 · 120 | 0 / 19 · 387 |
| power | 0.7 / 0 · 363 (75) | 0 / 0 · 271 | 0 / 0 · 147 | 2.3 / 0 · 308 |
| key_pinch | 0 / 0 · 596 (79) | 0 / 0.6 · 625 | 0 / 1.5 · 140 | 0 / 0 · 345 |

### 정리

- **ik / contact가 휙 움직이는 이유**: affine 엄지는 대립(12번)이 늘 0이라, 0→70°의 대립 전체가 핀치 직전 25 mm 안에 몰린다.
  거리로 켜고 끄는 방식이면 게이트를 다듬어도 해결되지 않는다.
- **dexpilot**: 가장 부드럽다. 하지만 엄지 tip 센서에 하중이 한 번도 안 걸리고 주먹도 안 닫힌다.
  손끝만 맞추니 13·15번이 0에 머문다.
- **keyframe**: 엄지가 손가락 3개 모두와 센서끼리 핀치하고, 13 mm 글러브 오차에도 유지된다.
  - 엄지 이동량은 다가가서 놓는 왕복 기준 353°로, 최단 경로 348°와 같다. 갈팡질팡이 없다는 뜻이다.
  - 그래도 최대 속도가 사람의 약 5배인 이유:
    - LEAP 엄지가 사람보다 관절각을 약 2.5배 더 움직여야 한다.
    - IDW 전환이 S자라서 가운데에서 빠르다.
  - 이론적 하한은 약 100°/s(이동량 비 × 사람 속도)라서 아직 약 2배 여유가 있다.
- **처음 시도에서 배운 것**:
  - Gaussian Nadaraya–Watson(σ 20°)은 사실상 최근접 전환이다. 키프레임 사이 중간에서 약 6° 안에 가중치가 뒤집힌다.
  - fist/power를 affine(12 ≈ 0)으로 두면 핀치 키프레임(12 ≈ 70–100)과 이웃끼리 로봇 자세가 크게 달라서, 그 사이를 지날 때 엄지가 휙 움직인다.
  - 키프레임끼리 로봇 자세가 서로 **일관돼야** 한다.
- **남은 것**:
  - fist에서 엄지 하중 0. DexPilot 엄지가 손가락 위를 누르지 않는다.
  - key pinch는 검지 옆면 목표가 없다.
  - 동작 사이를 연속으로 오가는 시퀀스 테스트를 해야 한다.

## 공정한 DexPilot · ResPilot식 GP 잔차 (12/09)

### 추가한 방법

- **`dexpilot_cal`**: DexPilot의 scale 1.6은 MediaPipe 입력용이라 우리 손에서 wrist→tip이 54–86 mm 어긋났다.
  open·fist 자세의 검지·중지·약지 끝으로 `robot_tip ≈ o + s·human_tip`을 최소제곱으로 맞춰 scale과 원점을 정한다.
- **`gp_affine` / `gp_dexpilot` / `gp_affine_nomid`** (`retarget/residual_gp.py`): ResPilot(arXiv 2409.09140)의 구조.
  - `q = base(h) + Σ_finger GP_finger(h_finger)`. 손가락마다 GP가 하나고, 입력은 **그 사람 손가락의 관절각 4개뿐**이다.
  - 라벨은 keyframe과 같다. 다만 **부분 라벨**이다: 핀치 키프레임은 엄지와 그 손가락만 학습한다.
  - 중간점: `open~핀치` 사람 자세에 `0.5·(q_open + q_핀치)`를 라벨로 준다. `_nomid`는 중간점이 없다.
  - RBF, length scale은 10–80°에서 marginal likelihood로 고른다. 학습 자세에서 멀어지면 잔차가 0이 되어 base로 돌아간다.

### 결과 (V7, gap 0, 엄지 tip / 손가락 tip Fz N · 엄지 최대 속도 deg/s)

| 동작 | keyframe (IDW) | gp_affine | **gp_affine_nomid** | gp_dexpilot |
|---|---|---|---|---|
| pinch_index | 2.0 / 2.0 · 205 | 1.3 / 0.6 · 123 | **1.9 / 1.7 · 135** | 1.7 / 1.5 · 146 |
| pinch_middle | 1.6 / 1.5 · 220 | 2.0 / 0.9 · 198 | **2.4 / 2.2 · 219** | 1.9 / 2.2 · 228 |
| pinch_ring | 4.9 / 8.7 · 267 | 18.8 / 0 · 192 | 0 / 8.7 · 202 | 0 / 10.2 · 359 |
| tripod | 1.9 / 2.3 · 249 | 2.4 / 2.2 · 128 | **2.3 / 2.0 · 143** | 1.6 / 2.6 · 224 |
| fist | 0 / 18.9 · 387 | 0 / 20.3 · 123 | 0 / 15.7 · 230 | 0 / 0 · 269 |
| power | 2.3 / 0 · 308 | 0 / 0 · 186 | 0 / 0 · 241 | 0 / 0 · 271 |
| key_pinch | 0 / 0 · 345 | 0 / 0 · 143 | 0 / 0 · 129 | 0 / 0 · 174 |

`dexpilot_cal`: 모든 핀치에서 엄지 하중 0, 최대 속도 310–390°/s. 스케일을 맞춰도 결론은 같다.

### 정리

- **GP가 IDW보다 부드럽다** (최대 속도 120–240 vs 205–390°/s). 손가락별 입력이라 다른 손가락이 움직여도 엄지가 흔들리지 않는다.
- **중간점은 오히려 나쁘다**. 관절공간 직선 보간이 실제 접근 경로를 대표하지 못한다(pinch_index 1.3 / 0.6).
- **pinch_ring은 모든 방법에서 실패한다. 원인은 라벨이 아니라 경로다.**
  - 명령 엄지 ≈ [96, 64, 90, 20]은 맞다(키프레임 오차 ≤ 3°).
  - 실제 엄지 ≈ [68–88, 33–55, 75–87, 12–22], `blocked_deg` 26–32°. 다가가는 도중 엄지가 다른 손가락에 걸린다.
  - 즉 "최종 자세"만 라벨로 주는 방식은 충돌 없는 접근 경로를 보장하지 못한다.
- **gp_dexpilot**: fist가 아예 안 닫힌다(0 / 0). DexPilot base의 손가락 오차를 엄지 GP가 메우지 못한다.

## pre-contact 키프레임 + 운영자 squeeze로 누르기 (`precontact`, 12/09)

**왜**: 지금까지의 keyframe/GP 라벨은 "눌린 자세"까지 정해서, 접촉력을 운영자가 아니라 라벨이 결정했다
(gp_affine pinch_ring 18.8 N). 촉각 데이터에서는 힘이 운영자 의도에서 나와야 한다.
그래서 retargeter가 맡는 일을 "접촉 직전까지 가져다 놓기"로 줄였다.

### 구조 (`retarget/precontact.py`)

1. **기하 (pre-contact)**: per-finger GP(affine base, midpoint 없음). 핀치 라벨은 센서끼리 **닿기만** 한 자세다(squeeze 0 mm).
2. **squeeze 측정**: 핀치 키프레임마다 사람 엄지 끝이 가장 가까웠던 손끝(tripod는 두 손끝의 중점)을 anchor로 자동으로 잡는다.
   - `squeeze = s_k + 3 mm − s(h)`, 여기서 `s`는 anchor 패드 법선 방향의 엄지 끝 위치(부호 있음)다.
   - 세게 쥐면 글러브에서는 손끝이 겹친다. 그래서 거리만 쓰면 접촉을 지나서 다시 커진다. 법선 방향으로 재야 단조롭다.
   - 패드 법선은 글러브 골격에서 구한다: 손바닥 가로축 × 끝마디 뼈.
3. **contact latch**: 쥐는 동안 글러브의 엄지 각도도 바뀐다(말림). stage 1은 이걸 로봇 엄지 이동으로 바꾸고, 접촉점이 38–54 mm 미끄러졌다.
   - 그래서 접촉하는 동안은 엄지와 그 손가락을 그 키프레임의 닿는 라벨 쪽으로 당긴다. 가중치는 `squeeze / 3 mm`이다.
   - 게이트: stage-1 출력이 라벨에서 25–45° 안일 때만 켠다. 이게 없으면 power에서 글러브 엄지 끝이 중지 끝을 지나가면서 latch되고, 1545°/s로 튀었다.
   - hysteresis: 한번 잡히면 squeeze가 0이 될 때까지 유지한다. squeeze 자체가 stage 1을 라벨에서 멀어지게 하기 때문이다.
4. **press**: 엄지와 그 손가락 관절을 1차 선형 스텝으로 움직인다. 두 패드가 법선 방향으로 `2.5 × squeeze` mm 가까워지는 최소 노름 변화다.
   - 이미 닿아 있으니 관절은 못 따라가고, 위치 제어기가 그 잔차를 힘으로 바꾼다.
   - 두 패드 목표 + 자세 유지 IK로는 요청 깊이의 절반만 나왔고 힘도 거의 그대로였다.

시뮬 fake hand의 squeeze는 `gesture_pose(..., gap_mm < 0)`로 만든다. 엄지 CMC는 거의 그대로 두고 MCP/IP를 말아서, 엄지 끝을 손가락 패드 안쪽으로 넣는다.

### 결과: squeeze 프로토콜 (`python3 -m leap_teleop.sim.squeeze`)

닿기 → +2 / +4 / +6 mm 더 쥐기 → 다시 닿기. 엄지 tip / 손가락 tip Fz (N).

| 동작 | 방법 | 닿기 | +2 | +4 | +6 | 풀기 | 엄지 최대 °/s |
|---|---|---|---|---|---|---|---|
| pinch_index | **precontact** | 2.2 / 2.6 | 2.9 / 3.0 | 3.4 / 3.1 | 3.5 / 2.8 | 2.2 / 1.3 | 117 |
| | gp_affine_nomid | 1.8 / 2.0 | 4.8 / **0** | 8.0 / **0** | 7.3 / **0** | 0.9 / 0 | 123 |
| pinch_middle | **precontact** | 2.2 / 2.4 | 2.7 / 2.8 | 3.0 / 2.9 | 3.3 / 2.7 | 2.3 / 1.5 | 193 |
| | gp_affine_nomid | 2.3 / 2.2 | **0 / 0** | 0 / 0 | 0 / 0 | 0 / 0 | 199 |
| tripod | **precontact** | 0.6 / 0.5 | 1.2 / 1.7 | 2.5 / 4.1 | 2.6 / 3.7 | 0.3 / 0.1 | 125 |
| | gp_affine_nomid | 2.1 / 2.2 | 2.8 / 1.8 | 5.4 / **0** | 8.8 / **0** | 0 / 7.3 | 131 |
| pinch_ring | precontact | 1.1 / 8.5 | 1.1 / 8.4 | 1.6 / 8.2 | 1.7 / 8.7 | 1.4 / 8.9 | 203 |

비핀치 동작(precontact): fist 250°/s, power 234, key_pinch 138. gp_affine_nomid(230 / 241 / 129)와 같고, 잘못된 latch는 없다.

### 정리

- **힘이 운영자를 따라간다**: 더 쥐면 엄지 센서 힘이 단조로 오른다(index 2.2 → 3.5 N, tripod 0.6 → 2.6 N). 접촉도 두 센서에 계속 유지된다.
- **GP만 쓰면** 더 쥘수록 엄지가 미끄러져서 손가락 센서 쪽이 0이 된다. 라벨 기반 매핑은 squeeze를 "자세 이동"으로 해석한다.
- **동적 범위는 좁다**: 약 +1.3 N / 6 mm. 위치 제어 LEAP(kp 3 Nm/rad, 시뮬 값)의 강성에서 온다. `GAIN`은 실제 손에서 다시 맞춰야 한다.
- **pinch_ring은 그대로다**: 엄지가 약지 센서 옆을 친다(접근 경로 충돌, 12/08과 같은 원인).
- **풀 때 손가락 힘이 닿기 때보다 낮다**(index 2.6 → 1.3 N). 마찰 때문에 접촉점이 조금 밀려난 채로 남는다.
- **한계**: latch 중에는 엄지 접촉점이 라벨에 고정된다. 손 안에서 굴리기나 regrasp처럼 접촉점을 옮기는 동작은 이 구조로 못 한다.

## IK vs 학습 맵 (1): 연속 목표 per-frame IK (`cik_*`, 12/09)

학습 맵을 쓸 이유가 있는지 먼저 확인했다. 학습 맵이 쓸 것과 **같은 목표**를 매 프레임 IK로 푼다(`retarget/continuous_ik.py`). 게이트는 없다.
- affine 따라가기
- 핀치 간격 항: 로봇 센서 간 거리 ≈ 사람 엄지–손가락 거리 − calibration 때 닿은 거리. 가중치는 σ 50 mm로 넓다.
- 센서 면 접촉 항: 위치 + 마주봄. 가중치는 σ 15 mm로 가깝다.
- 가중치는 모두 사람 거리의 가우시안이라 연속이다.

변형은 세 가지다.
- `cik_warm`: 이전 해에서 시작한다. 일반적인 teleop IK다.
- `cik_cold`: 매번 affine에서 시작한다. 기억이 없다.
- `cik_warm_lam`: warm + 시간 평활 λ = 0.3.

### 시퀀스 벤치 (`python3 -m leap_teleop.sim.sequence`)

open → index → open → middle → index → tripod → fist → power → ring → open을 연속으로 한다(이동 1 s, 유지 0.8 s). 사람 엄지 최대 속도는 104°/s다.

| 방법 | 엄지 최대 / p99 °/s | 핀치(두 센서 모두 > 0.5 N) | 간격 충실도 ρ (index / middle / ring) | 지연 ms | 경로 의존 ° |
|---|---|---|---|---|---|
| ik (현재) | 537 / 253 | 1/4 | 0.89 / 0.35 / 0.51 | 40–100 | 0.1 |
| dexpilot_cal | 377 / 278 | 1/4 | 0.02 / 0.73 / 0.93 | 140–260 | **64.1** |
| gp_affine_nomid | **219 / 205** | 4/4 | 0.83 / 0.83 / 0.94 | 40–80 | 0 |
| precontact | 383 / 209 | 3/4 | 0.83 / 0.81 / 0.95 | 40–80 | 0 |
| **cik_cold** | **5059 / 2973** | 1/4 | 0.95 / 0.78 / 0.38 | 60–160 | 0 |
| cik_warm | 603 / 289 | 2/4 | **0.94 / 0.89 / 0.95** | 60–100 | 0 |
| cik_warm_lam | 455 / 207 | 2/4 | 0.94 / 0.89 / 0.95 | 40–100 | 0 |

간격 충실도는 사람이 60 mm 안일 때, 사람 엄지–손가락 거리와 명령 로봇 센서 거리의 Spearman 순위상관이다. 경로 의존은 open → index와 open → fist → power → index의 최종 명령 차이다.

### 정리

- **목표가 비볼록이다**: 같은 목표를 기억 없이 풀면(`cik_cold`) 엄지가 매 프레임 다른 해 가지로 갈아타서 5059°/s가 나온다.
  - "지금 손 → 로봇 자세"가 IK만으로는 연속 함수가 되지 않는다.
- **warm start가 그걸 기억으로 가린다**: 603°/s까지 내려가지만 주먹·power 전환에서 여전히 튄다(단독 fist 928°/s).
  - λ 평활은 603 → 455로 조금만 줄인다.
- **목표 자체는 좋다**: 간격 충실도가 cik 계열에서 가장 높다(0.94 / 0.89 / 0.95). GP(0.83)보다 사람 손의 벌어짐·오므림을 잘 따라간다.
- **GP는 가장 부드럽다**: 219°/s. 다만 라벨 8개에서 나온 것이라 충실도가 낮다.
- **DexPilot은 경로에 의존한다**: projection 히스테리시스 때문에 같은 손 자세에서 64° 차이가 난다.
- **결론(가설)**: cik의 목표(충실도)를 GP 같은 매끈한 함수로 amortize하면 둘 다 얻을 수 있다. 이것이 학습 맵을 쓸 이유다.
- **목표 자체의 빈틈**:
  - tripod: 사람 엄지는 검지와 중지 사이에 있는데 목표는 검지 끝만 본다.
  - ring: 충돌 항이 없다.
  - 학습 맵에서는 이 둘을 넣어야 한다.
- **이 경로 의존 테스트로는 warm IK의 히스테리시스가 안 잡혔다**: 두 경로가 같은 가지로 수렴했다. 더 강한 테스트(다른 핀치에서 접근)가 필요하다.

## 손 모델

지금 사람 손의 **골격은 Manus 스켈레톤 그대로**(리타게팅 테스트에 필요한 부분)이고, 겉모양만 캡슐이다. Manus 손 메시는 Manus Download Center(계정 필요)의 Unity/Unreal 플러그인 안에 있다. 받으면 마디별 메시로 잘라 같은 골격에 붙일 수 있다.

## 한계

- 접촉 모델은 URDF 충돌 형상(박스 + 손끝 메시) 수준이다. 패드의 실제 곡면·마찰·Paxini 모듈은 없다.
- 사람 손은 한 사람(Manus 템플릿) 크기다.
- LEAP 액추에이터 게인은 실물 Dynamixel 값과 맞춘 것이 아니다 (kp 3 N·m/rad, 토크 한계만 URDF 값).

## 엄지 IK 센서 면 정렬 항 (thumb_face, 12/09)

`ManusLeapRetargeter` (production) 엄지 IK에 `+ λ·w(d_h)·(1 + n_thumb·n_partner)²` 항을 추가했다. 설정 `config/manus_leap.yaml`의 `thumb_face`이고 **기본 꺼짐**이다. 끈 상태의 출력은 이전 코드와 비트 단위로 같다(합성 녹화 index/ring, 최대 차이 0°).

- n: Paxini tip 센서 활성면의 바깥쪽 법선. `assets/leap_v7/sensors.json`의 CAD fit 값이다(source: cad). 법선은 CAD 센서 몸체에서 가장 얇은 축이고, 부호는 하우징→taxel 방향과 일치한다(thumb 0.75, index/ring 0.88). **실물 장착 방향은 아직 확인하지 않았다.**
- w: 사람 엄지 끝–상대 손끝 거리를 기준으로 [near, far] = [15, 50] mm 사이에서 smoothstep. 상태가 없다.
- 상대 손끝: index는 keypoint를 쓰고, ring은 Manus raw node `Ring/TIP`를 쓴다. 노드가 없으면 항이 꺼진다.
- 검증: `python3 -m leap_teleop.sim.face_replay` (합성 녹화, off/on A/B, 같은 One Euro + clip + 120°/s slew), `python3 -m leap_teleop.tools.check_sensor_faces` (FK로 센서 면 중심·법선).

시뮬 결과 (합성 녹화: 3 s 동안 천천히 닫기 → 간격 10 mm → 18 mm로 다시 벌리기 → 0 mm):

| | n·n (가까울 때 평균, −1 = 마주 봄) | 다시 벌릴 때 사람/로봇 mm | 첫 접촉 | 접근 경로 하우징 간섭 | 엄지 최대 명령 속도 °/s |
|---|---|---|---|---|---|
| index off | +0.42 | 8.0 / 9.7 | tip–tip | 0 | 98 |
| index w=1 | +0.40 | 8.0 / 10.2 | tip–tip | 0 | 98 |
| index w=2 | +0.37 | 8.0 / 10.4 | tip–tip | 2 tick, 0.2 mm | **182** (slew 후 120) |
| index w=4 | +0.34 | 8.0 / 10.5 | tip–tip | 3 tick, 0.4 mm | 98 |
| ring off / w=1–4 | +0.72 → +0.69 | 2.6 / 0 | 없음 (47 mm 못 미침) | 0 | 98 |

결론
- 이 항은 면을 **약간만** 돌린다. 원인: 위치 항이 엄지 끝점(tip head)을 검지 끝점에 맞추게 되어 있어서 끝–끝 자세가 강제되고, `ip_joint: affine`이라 IK가 쓸 수 있는 자유도가 3개뿐이다. 4관절을 모두 풀고(ip_joint: ik) w=8로 올리면 n·n이 −0.42까지 가지만, 명령이 1075°/s로 튀고 하우징이 20 mm 간섭한다.
- 다시 벌리는 움직임은 모든 설정에서 유지된다(로봇 ≥ 사람). 지연 0.23 s는 off/on이 같고, 필터와 slew 때문이다.
- ring: 기존 IK는 약지에 닿지 않는다. pinch blend가 검지만 보기 때문이다. 정렬 항으로는 해결할 수 없다.

### 위치 항을 센서 면 중심으로 (thumb_face.target: sensor)

- pinch blend의 목표를 "검지 tip head"에서 **partner 센서 면 중심 + 사람 엄지–partner 벡터**로 바꿨다. partner가 ring이면 약지를 따라간다. 엄지 쪽에서 맞추는 점도 같은 가중치로 tip head에서 **엄지 센서 면 중심**으로 옮겨간다. `Ring/TIP` 노드가 없으면 기존 동작을 그대로 쓴다.
- 면 중심은 taxel 평균점이 아니라, 평균점에서 법선 방향으로 간 **CAD 센서 몸체의 바깥 표면** 점이다. 평균점보다 7.1–7.2 mm 바깥에 있다(돔 모양 + 외피). 평균점끼리 맞추면 손가락이 약 15 mm 파고들어 하우징이 같이 닿는다.
- 운동학 재생 A/B (face_replay, w = 0/1/2/4): index는 n·n이 +0.42에서 +0.36→+0.25로, 닫았을 때 침투는 −6.3에서 −2.9→+4.7 mm로 바뀌었다. 첫 접촉은 w ≤ 1까지 tip–tip이고 w ≥ 2부터 housing이다. ring은 47 mm 못 미치던 것이 8–16 mm까지 다가가지만 닿지는 않는다.
- 기하 상한 (지금 녹화의 손가락 자세, 하우징 충돌 없이 센서 중심끼리 3 mm 안에서 엄지 4관절을 자유롭게 썼을 때): index는 n·n 최선 −0.19인데 IP를 −23°로 젖혀야 한다. ring은 −0.30인데 12번 관절 120°(한계), IP −76°가 필요하다. 지금 손가락 자세로는 면끼리 완전히 마주 보는 핀치를 할 수 없다.
- 영상: `python3 -m leap_teleop.sim.face_video --partner index|ring --weight 1` (물리 + taxel, off | on 나란히).

### 센서 바닥 면끼리 마주 보게: pulp 모드 (thumb_face.target: pulp)

목표: 엄지와 손가락의 tip 센서 **바닥 면(pulp)이 서로 마주 보고 닿게** 유도. 핀치뿐 아니라 tripod, 주먹, key pinch, power도 망가뜨리지 않아야 한다.

**구조** (`retarget/pulp_pinch.py`, `ManusLeapRetargeter.pulp_ik`)
- 손가락 f(index, middle, ring)마다 가중치 `w_f = smoothstep(|사람 엄지끝 − f 끝|, 15–50 mm) × tip_gate_f`. 상태 없음, 선택 없음.
  - `tip_gate`: `|엄지끝 − f의 DIP 노드| − |엄지끝 − f 끝|`이 0→10 mm에서 0→1. 사람 엄지가 손가락 **끝**에 있으면(핀치 약 +20 mm) 1, 손가락 **중간**에 걸쳐 있으면(주먹·key pinch·power ≤ 0) 0. DIP 노드가 없으면 1.
- w_f > 0인 손가락이 있으면 엄지 4관절 + 그 손가락들(각 4관절)을 한 번에 푼다. 항:
  - 센서 면 중심 간 벡터 = 사람 엄지–손끝 벡터 × scale − press_mm·w·n_f (운영자가 벌리면 로봇도 벌어짐, 닿으면 press만큼 더 들어감)
  - `weight·w·(1 + n_t·n_f)²` (면이 마주 보게)
  - 손가락은 기존 명령에서 최대 `finger_dev_deg·w`, 엄지 IP는 글러브 값에서 최대 `ip_dev_deg·β`
  - 엄지 12번 관절 상한 `thumb_palm_max_deg` = 110°: V7 CAD 시뮬에서 113–117°를 넘으면 thumb_pip이 손바닥 하우징(palm_lower)에 닿아 엄지가 막혔다 (pinch_middle에서 13 N, 6° 부족).
- 비볼록이라 가중치가 변할 때 해가 다른 가지로 점프한다. 해(엄지, 손가락 보정량)의 변화를 `max_rate_dps` = 300°/s로 제한하고, pulp 모드를 빠져나온 뒤에도 기존 IK 해를 따라잡을 때까지 같은 제한을 둔다.
- solver: 한 관절씩 미는 forward-difference Jacobian에서 바뀌지 않은 체인의 FK를 캐시 (p99 53 → 14 ms).
- 기본 설정: weight 8, finger_prior 0.1, pulp_smooth 0, press_mm 6, finger_dev_deg 20, ip_dev_deg 30.

**시퀀스 벤치** (물리, open → pinch_index → open → pinch_middle → pinch_index → tripod → fist → power → pinch_ring → open)

| | 엄지 최대 / p99 °/s | n·n (index / middle / tripod / ring) | 간격 따라가기 ρ (i/m/r) | 경로 의존 |
|---|---|---|---|---|
| ik (production) | 537 / 253 | +0.15 / +0.67 / +0.47 / +0.80 | 0.89 / 0.35 / 0.51 | 0.1° |
| ik_pulp | 373 / 346 | −0.48 / −0.65 / −0.34 / −0.38 (ring은 접촉 없음) | 0.91 / 0.89 / 0.94 | 11.2° |

센서끼리 닿은 핀치에서 Fz는 0.3–0.7 N (ik는 index만 엄지 1.8 / 검지 2.9 N, 나머지 0). 검지 close→살짝 벌림 영상에서 운영자 10 mm일 때 로봇 센서 간격 off −0.1 / pulp 9.3 mm, 18 mm로 벌리면 off 3.3 / pulp 20.0 mm.

운동학 확인 (같은 시퀀스, 손가락 관절까지 포함한 최대 명령 속도): off 537 °/s → pulp 416 °/s. 남은 최대값은 핀치에서 빠질 때 손가락 옆 관절(1, 9) 보정량이 `finger_dev·w` 경계를 따라 줄어드는 구간이다.

다른 동작에서 pulp − off 최대 차이 (운동학, 홀드 끝):

| | 엄지 ° | 손가락 ° | 가중치 |
|---|---|---|---|
| fist | 0.1 | 0.0 | 없음 (gate 0) |
| key_pinch | 0.1 | 0.0 | 없음 |
| power | 10.9 | 4.6 | index 0.23 |
| pinch_index / middle / ring, tripod | 24–39 | 20 | 1.0 |

**한계**
- **ring은 face-to-face가 안 된다.** 마주 보게 하려면 엄지 12번 관절이 약 120°여야 하는데, 그 전에 thumb_pip이 손바닥 하우징에 닿는다. 상한 110°에서는 엄지 센서가 약지 하우징 옆면에 닿는다. CAD 기준이고 실물에서 확인이 필요하다.
- 힘이 작다: 센서끼리 닿아도 Fz 0.3–0.7 N. 시뮬 LEAP의 위치 제어 강성이 낮아서 press 6 mm가 관절 오차 1° 정도에 그친다. 실기에서 press_mm를 다시 맞춰야 한다.
- 경로 의존: 운동학 4°, 물리 11°. 비볼록 + warm start + 속도 제한의 기억 때문에, 같은 손 자세라도 지나온 길(바로 핀치 vs 주먹→power→핀치)에 따라 검지 옆 관절과 엄지 13번 해가 다르다. 학습 맵으로 넘어가야 하는 근거와 같은 현상이다.
- 이 모드는 상대 손가락도 최대 20°·w 움직인다 (처음 범위였던 "상대 손가락은 기존 명령 유지"와 다르다). 손가락을 고정하면 면 정렬 상한이 index −0.19였다.
- `tip_gate`는 Manus raw node `X/DIP`가 distal 관절이라는 가정이다. 실제 녹화에서 노드 이름과 위치를 확인해야 한다.
- 영상: `python3 -m leap_teleop.sim.face_video --partner index` (close → 살짝 벌림 → close), `--sequence` (여러 동작).

## 컵 잡기와 촉각 접촉 (`glove_grasp`, 12/23)

녹화에는 물체가 없으므로, 손을 쥐는 take(A01, F02)의 닫는 동작으로 가상 원통을 쥐게 한다.

```bash
MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.glove_grasp ~/shapeup_manus --methods ik ik_tactile_unbend --objects cup bottle
```

- 결과: `sim_out/grasp/grasp.md`, `grasp.json`, `grasp.png` (파란 센서 = 물체에 0.3 N 넘게 닿음).
- 설정 바꾸기: `glove_replay`와 `glove_grasp` 모두 `방법@설정=값`을 받는다. 예: `"ik@pinch_blend_mm=10:80"`,
  `"ik@fist_override_deg.thumb_cmc_side=60"`. 여러 개는 `@`로 잇는다.
- 쥐는 정도: 물체에 맞는 만큼(`glove_grasp.CLOSING`)부터 0.2 더 쥔 것까지. 이 관계는 12/22 골격에서 쟀고, 손가락 살 두께 8 mm는 가정이다.

| 물체 | 방법 | 엄지 센서 접촉 | 버틴 방향 /6 |
|---|---|---|---|
| cup Ø75 | ik / ik_tactile_unbend | 4% / 4% | 2.4 / 2.3 |
| bottle Ø65 | ik / ik_tactile_unbend | 38% / 33% | 2.6 / 3.4 |

- 한계: 물체가 딱딱하고 위치는 가정이다. 힘 값은 보정 안 된 gain 기준이다.
- 고친 버그: `sensors.json`의 `thumb_pad`가 뒤집혀 있어 눌러도 거의 0으로 읽혔다. 그 전에 잰 엄지 pad 값은 버린다.

## 엄지만 IK + 촉각 센서 (`ik_tactile`, 12/24)

손가락은 affine, 엄지만 IK (WHIRL 2609.06009와 같은 구조). 코드: `retarget/thumb_tactile.py`. 기본값은 그대로 `ik`이고, 실물에서는 `leap_manus --thumb tactile`(= `ik_tactile_unbend`) 또는 Control Hub의 "엄지 새 IK"로 켠다. 실물은 아직 시험하지 않았다.

12/22 녹화 40개로 본 `ik` 엄지의 문제:

1. 목표가 닿지 않는 곳에 있다. 엄지 뿌리에서 173 mm(중앙값)인데 LEAP 엄지는 140 mm까지 닿는다. 검지 길이비 1.57을 엄지에도 썼기 때문이다.
2. 15번(IP)이 과하게 움직인다. 편 손~주먹에서 사람 IP는 약 12도 변하는데 이를 0~70도로 늘린다.

수정: 검지 MCP 기준 + 엄지 길이비 1.33, 엄지 끝 대신 센서 면 중심, 끝마디 방향 항과 관절 자세 항(2506.09384), 가장 가까운 손가락의 센서로 당김.
`ik_tactile_unbend`는 핀치 때만 손가락 DIP/PIP를 30/15도까지 덜 굽힌다. `whirl`은 논문 식(좌표 정렬은 논문에 값이 없어 우리 것을 씀).

| 40개, 핀치 33번 | `ik` | `whirl` | `ik_tactile` | `ik_tactile_unbend` |
|---|---|---|---|---|
| 엄지 속도 p99 (도/s, 중앙값) | 419 | 204 | 247 | 252 |
| 두 센서 모두 접촉 | 2 | 0 | 1 | 10 |

설정을 고른 데이터와 평가한 데이터가 같다. 컵 벤치에서는 엄지 센서 접촉이 나아지지 않았다 (컵 4%, 병 33~38%).

알려진 문제 (12/24 시뮬): 약지 핀치는 12번 관절 상한 110도 때문에 약 8 mm 못 미친다(D04). 0.5초 안팎의 빠른 핀치는 속도 제한 120도/s 때문에 늦는다(D10). 검지 pulp 핀치를 유지하는 동안 15번이 -20~+25도를 오간다(D02). 주먹에서 엄지가 손가락을 덮지 않고 옆에 선다(A01).

**좌우 벌림 부호 수정 (12/24 실물)**: 위 표는 수정 전 값이다. 실물에서 세 손가락이 좌우로 반대로 움직였다. 글러브 `*Spread`는 +가 검지 쪽, LEAP `*_side`는 +가 약지 쪽인데 `side_gain`이 +1이었다. -1로 바꾼 뒤 두 센서 모두 접촉은 `ik` 2/33, `ik_tactile_unbend` 13/33이다. 가상 손(`human_hand.py`)의 spread 부호도 실제 글러브에 맞췄다. 그 전에 학습한 `learned` 가중치는 다시 학습해야 한다.

## 가상 손가락 opposition과 촉각으로 센서 더 쓰기 (`ik_tactile_power`, `ik_touch`, 12/24)

시뮬 전용이다. `leap_manus --thumb tactile`은 여전히 `ik_tactile_unbend`다.

- **`ik_tactile_power`**: 손을 쥐면 엄지 목표를 검지·중지 끝의 평균(virtual finger) 기준으로 옮긴다. 12/22 녹화에서 손가락 끝 기준 엄지 위치 오차(중앙값)가 살짝 쥘 때 42 → 17 mm, 꽉 쥘 때 29 → 3 mm.
- **`ik_touch`** (`retarget/touch_recruit.py`): 위에 더해 촉각으로 두 가지를 한다. 물체 모양은 쓰지 않는다.
  1. 손가락 마디(pad)가 닿고 손끝이 안 닿으면, 마디가 누르는 깊이를 유지하면서 손끝을 감는다. `A = [n_tip J_tip; n_pad J_pad]`, `dq = A^+ (u, 0)`.
  2. 손가락이 닿고 엄지가 안 닿으면, 엄지를 virtual finger 쪽으로 닿을 때까지 넣는다.
- 검지·중지·약지가 모두 굽을 때만 켜지고 이동량에 상한이 있다.

엄지를 마주 댄 가상 손(대립 35/50/65도, 벌림 0/15도), 조정에 쓰지 않은 물체 높이 ±10 mm, 방법마다 12회:

| | `ik` | `ik_tactile_unbend` | `ik_tactile_power` | `ik_touch` |
|---|---|---|---|---|
| 컵: 닿은 센서 /8 | 2.8 | 2.9 | 3.1 | **4.4** |
| 컵: 엄지 접촉 | 33% | 58% | 83% | **92%** |
| 병: 닿은 센서 /8 | 1.2 | 2.1 | 2.2 | 2.3 |

- 실제 녹화(A01, F03, 방법마다 18회)로 쥔 컵의 엄지 접촉: 0% → 39% (F02는 편 손에서 시작하는 쥐기가 없어 빠졌다). 녹화 40개의 두 센서 핀치: 14/33 (`unbend` 13/33).
- 엄지 속도 p99는 254 → 369도/s로 늘었다 (손 드라이버가 120도/s로 제한).
- 안 된 것: 손끝이 먼저 닿은 병에서 마디를 밀어 넣으면(`touch.seek_pad=true`) 엄지와 손끝의 균형이 깨져 접촉이 줄었다. 그래서 껐고, 병에서는 검지·중지 마디가 여전히 0%다.
- 한계: 물체는 단단한 원통이고, 센서 지연과 잡음은 넣지 않았다. 실물에 쓰려면 녹화기가 여는 Paxini 값을 텔레옵으로 보내는 경로가 필요하다.
- `glove_grasp`는 이제 편 손에서 시작하는 쥐기만 쓴다. 위의 12/23 표와 바로 비교할 수 없다.
- 설정 바꾸기: `"ik_touch@touch.rate_mm_s=12"`, `"ik_tactile_power@thumb.power=0.6"`.

## Power grasp 모드 (`power_guide`, `power_touch`, 12/24)

`leap_manus --thumb tactile --grasp power` (Control Hub: "power grasp 모드"). 기본값은 꺼짐이다. **시뮬레이션에서만 확인했다.**

12/24 텔레옵 녹화의 실물 grasp 15개에서 엄지는 검지 앞에 서 있었고, 중지와 약지 센서면은 엄지 방향에서 61°, 84° 벗어나 있었다 (실측 관절의 중앙값). 저장된 grasp 자세나 물체 정보 없이, 손이 닫힐 때만 명령의 자유도를 줄인다 (`retarget/power_guide.py`).

- 손가락: 세 손가락의 평균 굽힘 + `finger_free`(0.4) × 각자의 차이. DIP은 PIP에 연동하고 벌림은 `side_free`(0.3)배.
- 엄지: 세 손끝의 평균(virtual finger)을 마주 본다. 손바닥을 가로지르는 어긋남을 `oppose`(0.8)만큼 줄인다. 벌림은 운영자의 엄지와 가장 가까운 손끝의 거리를 따른다.
- 운영자에게 남는 것: 닫는 정도와 속도, 엄지 벌림, 손가락별 차이의 40%.
- `power_touch`: 여기에 `ik_touch`의 촉각 보정을 더한 것. 실물은 촉각이 텔레옵에 연결되지 않아 아직 쓸 수 없다.

12/24 녹화의 닫는 동작으로 상자, 컵, 병을 쥔 결과다. 설정을 고르는 데 쓰지 않은 grasp 7개 × 물체 3개 × 높이 2개 = 방법마다 42번.

| | `ik` | `ik_tactile_unbend` | `power_guide` | `power_touch` |
|---|---|---|---|---|
| 닿은 센서 (8개 중) | 1.2 | 1.9 | 2.4 | 2.7 |
| 엄지와 손가락 센서가 함께 닿음 | 24% | 62% | 69% | 62% |
| 버틴 방향 (6개 중) | 2.9 | 5.1 | 5.5 | 5.5 |

한계: 물체 크기와 위치는 가정이다. 약지는 여전히 가장 적게 쓰인다. 상자에서는 이득이 작다. 엄지 명령 속도 p99가 130 → 189 °/s로 오른다 (드라이버가 120 °/s로 제한). 정밀 핀치에는 끈다.

정밀 핀치 (12/24 추가): 엄지가 손가락 하나에만 가까우면 (둘째로 가까운 손끝이 15–21 mm 이상 더 멀면) 두 power 모드 모두 뒤로 물러난다. 녹화 핀치 22개에서 검지 핀치는 그대로지만, 중지 핀치는 나빠지고 세 손가락(tripod) 핀치는 잡기로 처리된다.

## Tactile closing synergy (`synergy`, `synergy_touch`, 12/24 밤)

`leap_manus --thumb tactile --grasp synergy` (Control Hub: "tactile synergy 모드"). 기본값은 꺼짐이다. **시뮬레이션에서만 확인했다.**

power grasp 때 손가락 관절의 *비율*만 미리 정하고, 닫는 정도와 손가락별 차이는 운영자에게 남긴다. 물체 모양이나 grasp 목록은 온라인에서 쓰지 않는다.

- 오프라인 (`python -m leap_teleop.sim.closing_synergy --objective wrap`): 무작위 물체 120개를 닫는 명령 `m*`(관절 16개) 하나를 CEM으로 찾는다. 점수는 버틴 방향, 센서 8개를 고르게 쓰는 정도(마디는 손끝의 3배), 엄지와 손가락이 함께 닿는지다. 실측 모터 강성과 토크 한계를 쓴다.
- 온라인 (`retarget/tactile_synergy.py`): `q = m0 + s (m* − m0) + a e`, `명령 = y + w (q − y)`. `s`는 운영자의 평균 굽힘, `e`는 손가락별 차이(굽힘 0.9배, 벌림 0.7배), `y`는 `ik_tactile_unbend`, `w`는 닫힘 정도(핀치면 0). DIP과 엄지는 synergy만 따른다. 풀이는 p99 3 ms.
- `synergy_touch`(시뮬 전용): 닿은 손가락은 멈추고 안 닿은 손가락이 따라잡는다. `syn.source=current`면 촉각 대신 모터 전류로 접촉을 추정한다. 실물 텔레옵 루프에는 아직 연결되지 않았다.

처음 보는 닫는 동작 9개 × 처음 보는 모양 10개 = 방법마다 90번. 총 4 N에서 운영자가 멈춘다. 벤치는 `sim/grasp_bench.py`.

| | 닿은 센서 /8 | 그중 마디 | 엄지+손가락 | 버틴 방향 /6 | 총 힘 N |
|---|---|---|---|---|---|
| `ik` | 1.66 | 0.51 | 21% | 3.7 | 5.6 |
| `ik_tactile_unbend` | 1.91 | 1.00 | 37% | 4.6 | 5.6 |
| `power_guide` | 1.91 | 0.93 | 34% | 3.8 | 5.7 |
| `power_touch` | 2.11 | 0.91 | 38% | 3.9 | 6.5 |
| 버티기만 보고 찾은 synergy | 2.30 | 0.51 | 33% | 5.1 | 6.9 |
| **`synergy`** | **2.41** | **1.12** | **56%** | 4.8 | 5.8 |
| `synergy_touch` (전류) | 2.78 | 1.21 | 51% | 5.0 | 5.8 |
| `synergy_touch` (촉각) | 2.93 | 1.29 | 54% | 4.9 | 8.0 |

- 모드가 없는 `ik_tactile_unbend`가 기준이다 (동작과 물체를 함께 재추출한 95% 구간). `synergy`는 센서 +0.50 [0.14, 0.90], 엄지 대립 +19%p [2, 36]이고, 마디(+0.12 [−0.22, 0.47])와 버틴 방향(+0.19 [−0.14, 0.52])은 차이가 확인되지 않는다. **`power_guide`는 센서가 같고(0.00) 버틴 방향이 0.84 [0.33, 1.42] 적다.** 위 절의 이득이 이 시험에서는 재현되지 않았다.
- `synergy` − `power_guide`: 센서 +0.50 [0.24, 0.77], 버틴 방향 +1.03 [0.66, 1.49]. 버티기만 본 synergy와 비교하면 센서 수는 같고(+0.11 [−0.16, 0.38]), 마디 +0.61과 엄지 대립 +22%p가 늘고, 버틴 방향은 0.29 줄었다. 구간은 동작 단위 bootstrap 95%, 다중 비교 보정 없음.
- 촉각 되먹임의 센서 이득은 더 세게 쥔 것과 구분되지 않는다 (개발용 물체에서 멈춤 힘 6 N의 `synergy` 2.87, 4 N의 촉각 2.83). 전류 되먹임의 이득은 4 N에서만 있고 6–8 N에서는 없다.
- 첫 최종 시험은 무효로 했다. 물체를 방법마다 자기 첫 자세 앞에 놓아서 위치가 최대 107 mm 달랐다. 위치를 통일하고 물체를 새로 뽑아 방법은 그대로 두고 다시 쟀다. 닫는 동작 9개는 무효 시험에서 이미 한 번 썼다. 위 "Power grasp 모드" 표는 이 벤치로 잰 것이 아니다.
- **정정 (12/25):** 닫는 동작 9개 중 4개는 감싸쥐기가 아니었다 (109 s는 중지 핀치, 121·126·130 s는 tripod). 위 표는 "감싸쥐기만의 결과"로 읽으면 안 된다. 감싸쥐기만 다시 고른 시험은 아래 "Hand primitives" 절에 있다.
- 한계: 검지 손끝은 14%만 닿는다(`power_guide` 27%). 탐색 seed에 따라 결과가 다르다(2.41, 2.71). 운영자 1명, 단단한 물체, 녹화 재생이라 사람이 보면서 고치는 효과는 없다.

## Hand primitives (`primitives`, 12/25)

`leap_manus --thumb tactile --grasp primitives` (Control Hub: "동작 가이드 모드"). 기본값은 꺼짐이다. **시뮬레이션에서만 확인했다.**

자주 쓰는 동작 몇 개로 손을 이끌고, 각 동작은 숫자 하나로 움직인다. 물체 모양이나 크기는 쓰지 않는다.

| 동작 | 움직이는 숫자 | 안내 자세 |
|---|---|---|
| 검지 핀치 | 엄지–검지 거리 | 두 센서 면이 마주 보는 경로 (기구학) |
| 중지 핀치 | 엄지–중지 거리 | 시뮬레이션에서 찾은 경로 |
| tripod | 엄지–두 손가락 거리 | 시뮬레이션에서 찾은 경로 |
| 감싸쥐기 (검지 포함 / 검지 자유) | 평균 굽힘 | tactile closing synergy |
| 약지 핀치 | 없음 | 엄지 IK만 (센서 면이 55° 어긋남) |

- 동작은 손 모양 특징 13개로 읽고 (softmax) 비율로 섞는다. 확 바꾸지 않는다. 손을 펴거나 엄지가 멀면 안내가 사라지고 원래 IK가 된다. 많이 닫은 뒤에는 하던 동작을 조금 더 유지한다.
- 쉬는 손가락은 다른 손가락을 따라 움직이는 만큼을 빼고 운영자를 따른다. 손가락 벌림은 남는다.
- 코드: `retarget/hand_primitives.py`, `sim/pinch_paths.py`, `sim/pinch_search.py`, `sim/pinch_bench.py`, `sim/hand_modes.py`. 값: `assets/grasp_synergy/primitives_leap_v7.npz`.

**왜 필터가 아니라 자유도인가.** 12/24 녹화에서 빠른 떨림(5 Hz 이상)은 0.4° rms 이하다. 큰 것은 구조적인 오차다. 핀치할 때 쉬는 손가락이 15–35% 따라 굽고, 검지 DIP은 PIP과 반대로 움직인다.

| 명령의 성질 (일부는 학습에 쓴 녹화) | `ik_tactile_unbend` | PCA 5축 | `synergy` | `primitives` |
|---|---|---|---|---|
| 핀치 때 쉬는 손가락 굽힘 | 24.9° | 26.1° | 25.9° | **8.2°** |
| 글러브 5° 오차에 명령이 변하는 양, 감싸쥐기 / 핀치 | 5.9 / 7.3° | 3.5 / 4.2° | 7.2 / 8.7° | 4.2 / 3.9° |
| 닫은 손의 95%를 설명하는 축 수 | 7 | 4 | 5 | 3 |

**최종 시험** (학습과 개발에 쓰지 않은 동작과 물체, 한 번만 실행). 대괄호는 bootstrap 95% 구간, 다중 비교 보정 없음.

| 감싸쥐기, 방법마다 70번 | 닿은 센서 /8 | 그중 마디 | 엄지+손가락 | 버틴 방향 /6 | 총 힘 N |
|---|---|---|---|---|---|
| `ik_tactile_unbend` | 1.94 | 0.71 | 31% | 5.17 | 6.2 |
| PCA 5축 | 2.14 | 0.71 | 40% | 5.37 | 6.7 |
| `synergy` | 2.67 | 1.24 | 74% | 5.71 | 7.4 |
| **`primitives`** | **2.96** | **1.44** | 71% | 5.71 | 7.4 |

| 핀치, 방법마다 104번 | 필요한 센서가 다 닿음 | 버틴 방향 /6 | 검지: 닿음, 버팀 | 중지 | tripod |
|---|---|---|---|---|---|
| `ik_tactile_unbend` | 44% | 2.76 | 70%, 3.6 | 44%, 1.7 | 0%, 1.9 |
| PCA 5축 | 38% | 2.47 | 68%, 3.5 | 6%, 0.5 | 0%, 1.7 |
| `synergy` | 45% | 2.57 | 71%, 3.4 | 44%, 1.6 | 0%, 1.6 |
| **`primitives`** | **72%** | 3.55 | 91%, 3.2 | 56%, 2.1 | 47%, 4.9 |

- `ik_tactile_unbend`보다: 감싸쥐기 센서 +1.01 [0.54, 1.53], 버틴 방향 +0.54 [0.14, 1.00]. 핀치 센서 +28%p [11, 45], 버틴 방향 +0.79 [−0.21, 1.81] (확인되지 않음).
- `synergy`보다: 감싸쥐기 센서 +0.29 [−0.07, 0.66] (확인되지 않음). 글러브 5° 오차를 넣으면 +0.44 [0.09, 0.84].
- 글러브 5° 오차에서 핀치 센서는 38% → 56%, tripod는 0% → 19%다. tripod는 오차에 약하다.
- 센서가 다 닿으면서 잘 버틴 핀치는 18% → 16%로 나아지지 않았다. 검지 핀치의 버티기도 3.6 → 3.2다.
- 한계: 운영자 1명, 단단한 물체, 팔 없이 물체를 손가락 사이에 놓음. 감싸쥐기 총 힘이 1.2 N 더 커서 이득의 일부는 힘 때문일 수 있다. 핀치의 닫는 동작은 편 손과 녹화한 마지막 손 사이를 이은 것이다.
