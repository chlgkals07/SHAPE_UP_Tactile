# 학습 리타게팅 맵 설계 (D안, 12/09 초안)

Manus 장갑 → LEAP V7 teleop 리타게터를 **사람 손 자세만 입력으로 받는 매끈한 함수**로 바꾸는 설계다.
함수는 오프라인에서 목적함수로 학습한다. 아직 구현 전이다.

## 0. 요약

- **구조**: `q = base(h) + Δmax ⊙ tanh(g_θ(φ(h)))`
  - `base`는 상태가 없는 기존 맵이다. 1순위 후보는 `gp_affine_nomid`다.
  - `g_θ`는 Lipschitz 상한이 있는 MLP다. 출력은 엄지 4관절과 검지·중지·약지 관절의 **제한된 잔차**다.
- **학습**: 라벨 없이 목적함수로 학습한다(GeoRT 방식). 미분 가능한 V7 FK, Paxini 센서 면, 구 근사 충돌을 torch로 만들어 GPU 서버에서 돌린다.
- **실행**: 가중치를 `.npz`로 내보내고 numpy로 순전파한다. 1 ms 미만이 목표이고, User PC에 torch가 필요 없다.
- **목표 재정의**: n·n 최대화 대신 다음 세 가지로 바꾼다.
  1. 두 tip 센서의 **활성 영역끼리 접촉**
  2. 면 각도는 허용 범위(초기 45°) 안
  3. 센서 간격이 운영자 간격을 단조롭게 따라감
- **구조상 보장되는 것**
  - 경로 의존 0. 함수가 `h`만 보기 때문이다.
  - 명령 속도 상한. Lipschitz 상한 × 사람 손 속도다.
- **목적함수로 유도하는 것**: 핀치 접촉, 접근 경로 충돌 회피, 방향이 뒤집히지 않는 움직임.
- **가장 큰 위험**: 가짜 손과 실제 장갑의 차이(핀치 오차 10–35 mm). 실물 Manus 녹화 5–10분이 필요하다.

## 1. 왜 학습 맵인가 (`leap_retarget_sim.md`의 실험 근거)

| 관찰 | 근거 | 의미 |
|---|---|---|
| 엄지 IK 목적함수가 비볼록 | `cik_cold` 5059°/s, `cik_warm` 603°/s, pulp 경로 의존 11°. production `ik`는 경로 의존이 0.2° 이하지만(`sim.bench`), 거리 blend가 켜지는 순간 947°/s로 튀고 접근 중 되돌아간다(key_pinch rev 5.7) | 매 프레임 최적화는 "튐" 아니면 "기억(경로 의존)" 중 하나가 된다 |
| 대립 이동이 핀치 직전에 몰림 | affine 엄지의 12번은 항상 0이다. 그래서 0→70–100° 이동이 사람 간격 약 25 mm 안에서 일어난다 | 거리 게이트를 쓰는 한 속도가 튄다 |
| V7에서는 면 평행 자세를 만들 수 없음 | 최선 28°이고 엄지 IP −58°가 필요하다. offset 30/15는 간격 20 mm, 힘 0 | n·n을 밀면 접촉을 잃거나 관절이 크게 꺾인다 |
| 라벨이 최종 자세만 정함 | ring은 모든 라벨 방법에서 접근 중 충돌 | 충돌 loss가 접근 경로 전체에 걸려야 한다 |
| 상태 없는 함수가 가장 매끈함 | `gp_affine_nomid` 219°/s, 핀치 4/4, 경로 의존 0, 간격 충실도 0.83 | 방향은 맞다. 충실도와 접촉 질을 목적함수로 올리면 된다 |

## 2. 근거 논문과 가져올 것

| 논문 | 요점 | 가져올 것 | 가져오지 않을 것 |
|---|---|---|---|
| **GeoRT** — Yin et al., 2025, [arXiv 2503.07541](https://arxiv.org/abs/2503.07541) | 사람 손끝 → 로봇 관절 MLP(손가락별, tanh로 관절 범위 정규화). 라벨 없이 손실 5개로 학습한다: L_dir(작은 섭동 d에 대해 사람과 로봇 손끝 변위의 cosine), L_cover(Chamfer), L_flat(2차 유한차분), L_pinch(사람 손끝 거리 < 1 cm인 쌍은 로봇 손끝도 붙게, λ 1e3–1e6), L_col(시뮬에서 학습한 충돌 분류기). 사람 데이터는 사용자당 약 5분이고, 학습은 RTX 3060에서 3–5분, 실행은 1 kHz다 | 비지도 학습 틀, 섭동 기반 L_dir·L_flat, 핀치를 loss로 다루기, 실행 때 최적화가 없는 구조 | 손가락별 독립 네트워크(엄지는 어느 손가락과 핀치하는지 알아야 함), 손끝 점 맞추기(우리는 센서 면), coverage(목표가 작업공간 확장이 아님) |
| **ResPilot** — Naughton et al., CoRL 2024, [arXiv 2409.09140](https://arxiv.org/abs/2409.09140) | DexPilot식 keypoint-vector IK base + 손가락별 GP 잔차. GP 입력은 그 손가락의 사람 관절각이고, prior mean이 0이라 학습 자세에서 멀면 base로 돌아간다. 보정 자세 24개, 약 4.5분. 한계로 보정 데이터 과적합과 제약 최적화의 국소해를 든다 | base + 제한된 잔차 구조. 잔차가 0이면 기존 동작으로 돌아가는 안전성 | 라벨 기반 학습(라벨 8–24개로는 충실도에 한계), 실행 중 제약 최적화(warm start → 상태) |
| **AnyDexRT** — Wang et al., 2026, [arXiv 2607.08341](https://arxiv.org/abs/2607.08341) | 손끝 공간 매핑(partial Chamfer + 거리 보존 + local motion + 소수 앵커) + solver. **장갑이 핀치를 놓치기 때문에** 엄지와 손가락 끝 위치로 핀치 여부를 분류하는 분류기를 따로 둔다(정확도 95.5%) | 장갑 오차에 강한 핀치 신호: 거리 임계값 대신 학습한 연속 핀치 확률. 소수 앵커(손가락별 접촉 거리 보정) | 임계값(0.9) 전환, 이전 관절에서 시작하는 nearest-neighbour solver(상태) |
| **DexPilot** — Handa et al., ICRA 2020, [arXiv 1910.03135](https://arxiv.org/abs/1910.03135) | keypoint 벡터 IK + 거리 기반 핀치 projection + 히스테리시스 | 엄지와 손가락 사이 벡터를 목적함수에 쓰는 방식 | 히스테리시스(우리 측정에서 경로 의존 64°) |
| **Lipschitz MLP** — Liu et al., SIGGRAPH 2022, [arXiv 2202.08345](https://arxiv.org/abs/2202.08345) | 층마다 학습 가능한 Lipschitz 상한을 두는 weight normalization + 상한 곱의 정규화 항 | 명령 속도 상한을 **구조로** 보장 (‖Δq‖ ≤ L‖Δφ‖) | — |
| **cuRobo** — Sundaralingam et al., 2023, [arXiv 2310.17274](https://arxiv.org/abs/2310.17274) | GPU 병렬 충돌 회피 IK와 궤적 최적화. 로봇 형상을 구 집합으로 표현한다 | V7 링크를 구 집합으로 근사해 미분 가능한 거리 penalty로 쓰기 (GeoRT의 분류기 대신 거리값을 쓰면 여유와 gradient가 분명하다) | — |

## 3. 요구 사항 (합격 기준)

| # | 요구 | 측정 | 기준 |
|---|---|---|---|
| R1 | 같은 손 자세 → 같은 명령 | 강한 경로 의존 테스트(아래 6.1) | < 1° (필터 수렴 후) |
| R2 | 부드러움 | 시퀀스 벤치의 엄지 최대 / p99 속도(사람 104°/s) | ≤ 250 / 210°/s (GP 수준 이하) |
| R3 | 핀치 접촉 | 두 tip 센서 모두 > 0.5 N | index, middle, tripod 3/3. ring은 접촉만 |
| R4 | 접촉 위치 | 접촉점이 두 센서 활성 영역 안 | index, middle, tripod |
| R5 | 면 각도 | ∠(n_t, −n_f) | ≤ 45° (index, middle) |
| R6 | 운영자 간격 따라가기 | 간격 충실도 ρ (사람 60 mm 안) | ≥ 0.9 |
| R7 | 다시 벌리기 | 운영자가 벌리면 로봇 간격도 즉시 증가 | 지연이 필터 지연과 같고, 로봇 간격 ≥ 사람 간격 |
| R8 | 다른 동작 | fist, power, key_pinch: 하우징 간섭 0, base와 차이 ≤ 10° | — |
| R9 | 접근 경로 | 사람이 단조롭게 움직이는 구간에서 관절 방향이 뒤집히는 양(`rev`) | ≤ 1.5 |
| R10 | 장갑 오차 | `--gap-mm 13`에서 R3 유지 | index, middle |
| R11 | 실행 | numpy 순전파 | < 1 ms (User PC CPU) |
| R12 | 안전 | 엄지 12번 ≤ 110°, URDF 범위 | 출력단 clip + 학습 중 penalty |

One Euro 필터와 slew 제한은 맵 **뒤에** 그대로 둔다. 둘 다 시간 평활이고 같은 값으로 수렴하므로 R1을 깨지 않는다.

## 4. 설계

### 4.1 입력 특징 φ(h) (약 40차원, 모두 캘리브레이션으로 정규화)

- 글러브 관절각 20개를 open/fist span으로 정규화한다(affine이 쓰는 비율과 같음).
- 손바닥 좌표계에서 사람 엄지 끝 → 검지, 중지, 약지 끝 벡터 3×3개를 손 크기(scale 1.536)로 나눈다.
- 엄지 끝 → 각 손가락 DIP 노드 거리 3개. 손끝과 중간 마디를 구분하는 신호이고, `tip_gate`의 정보다.
- **보정된 간격** `ĝ_f = |엄지 끝 − f 끝| − d_f^contact` 3개. `d_f^contact`는 운영자가 그 손가락과 실제로 핀치했을 때 장갑이 잰 거리다. 장갑 오차 10–35 mm를 사람별 앵커로 흡수한다(AnyDexRT의 앵커 아이디어).
- 노드가 빠지면 해당 특징을 0으로 하고 마스크 비트를 붙인다. 학습 때 노드를 무작위로 빼서 이 경우도 학습한다.

### 4.2 출력과 네트워크

- `q = base(h) + Δmax ⊙ tanh(g_θ(φ))`. 출력 16개 중 쓰는 것은 엄지 4개 + 검지, 중지, 약지 각 4개 = 16개 전부다.
- 관절별 Δmax
  - 엄지: ±30°
  - 손가락 DIP, PIP: ±25°
  - MCP: ±10°
  - 옆 관절: ±8°
- 마지막 층을 0으로 초기화한다. 그러면 시작 출력이 base와 같고(ResPilot의 "잔차 0 = base"), base가 정한 엄지 해 가지를 그대로 이어받는다.
- MLP 구성: 40 → 128 → 128 → 128 → 16, SiLU, Lipschitz 층(Liu 2022). 파라미터는 약 40k이고 numpy 순전파는 수십 µs다.
- **base 선택 (실험 B1/B2)**
  - **B1 (1순위)**: `gp_affine_nomid`. 이미 상태가 없고 핀치 4/4가 된다. 그래서 잔차는 충실도와 접촉 질만 올리면 되고 작아도 된다.
  - **B2 (비교용)**: affine + 엄지 전체를 네트워크가 담당. 엄지 Δmax는 관절 범위 전체다. GeoRT에 가깝지만, 비볼록 가지 선택을 학습이 맡아야 해서 위험하다.
  - production 엄지 IK는 base로 쓰지 않는다. 상태가 있고 경로에 의존한다.

### 4.3 미분 가능한 모델 (torch, 학습 전용)

- **FK**: `leap_v7_right.urdf`를 배치 torch FK로 옮긴다(dex-urdf 기구학 + 관절 3, 7, 11의 +4 mm). `kinematics.load_chain`과 1e-6 m 안에서 같아야 한다(테스트).
- **센서**: `sensors.json`의 tip 센서마다 다음을 둔다.
  - 면 중심: 바깥 표면, taxel 평균에서 법선으로 +7.1–7.2 mm
  - 법선
  - 활성 영역: taxel 좌표의 2D 볼록 껍질을 센서 평면 위 타원으로 근사
- **충돌**
  - `meshes/*__hull.stl`을 링크마다 구 4–12개로 근사한다(표면 샘플 + greedy cover).
  - 인접 링크 쌍과 "핀치 중인 두 tip 센서" 쌍은 제외한다.
  - 검증: 무작위 q 1만 개에서 구 거리 부호와 MuJoCo `mj_collision`이 다르게 나오는 비율(false negative)이 1% 미만이어야 한다.

### 4.4 데이터

| 이름 | 내용 | 양 |
|---|---|---|
| D_play | 가짜 손(`sim/human_hand.py`) 무작위 관절 자세 | 20만 |
| D_pinch | 엄지 끝을 각 손가락 끝, tripod 중점, 검지 가운데 마디(key) 근처 0–40 mm에 둔 자세. 엄지 4관절을 IK로 풀어서 만든다 | 10만 |
| D_traj | 동작 사이 보간 궤적: open ↔ 각 동작, 동작 ↔ 동작, 핀치 근처를 스쳐 지나가는 경로. **L_dir, L_traj, R9가 이 데이터에 걸린다** | 궤적 2만 × 50 tick |
| D_aug | 위 데이터에 장갑 오차를 더한 것: 핀치 간격 offset 0–35 mm, 노드 잡음 2 mm, 노드 누락 | 실시간 생성 |
| D_real | 실물 Manus: random play, 손가락별 핀치(open → pinch → open 반복), tripod, key, power, fist, 천천히 쥐었다 풀기 | 운영자당 5–10분 (11/17 sync_test 2개, 125 s는 분포 확인용) |

### 4.5 손실

손가락별 핀치 가중치 `p_f(φ)`는 미분 가능하고 상태가 없는 함수다. 1차는 `ramp(ĝ_f) × tip_gate_f`이고, 실물 데이터가 생기면 AnyDexRT식 분류기로 바꾼다.
센서 면 간 부호 거리를 `g_R,f`(q)라 한다.

| 항 | 식 | 역할 | 출처 |
|---|---|---|---|
| L_base | ‖W (q − base)‖², 핀치 중에는 (1 − p) 배 | 운영자 자세 따라가기 | ResPilot |
| L_gap | Σ_f p_f · (g_R,f − s·ĝ_f⁺ + k·ĝ_f⁻)² | 간격 따라가기(R6, R7). ĝ < 0 (더 쥠)이면 센서 법선 방향으로 k만큼 더 들어가서, 위치 제어가 이를 힘으로 바꾼다 | GeoRT L_pinch, precontact의 squeeze |
| L_area | Σ_f p_f · ReLU(r_c − r_active)² | 접촉점이 활성 영역 안 (R4). r_c는 두 면 사이 최근접점의 센서 중심 거리다 | 신규 |
| L_face | Σ_f p_f · ReLU(∠(n_t, −n_f) − θ_tol)² | 면 각도는 허용 범위 안이면 0 (R5) | 신규 (n·n 최대화 대체) |
| L_col | Σ_pairs ReLU(r_i + r_j + m − ‖c_i − c_j‖)² + ReLU(q₁₂ − 110°)² | 하우징 간섭, 엄지-손바닥 상한 (R8, R12) | GeoRT L_col, cuRobo |
| L_dir | E_d[ReLU(−Δg_R,f · Δĝ_f)] (작은 섭동 d) | 사람이 벌리면 로봇도 벌어짐(부호 일치) | GeoRT L_dir |
| L_flat | E_d‖F(φ+d) + F(φ−d) − 2F(φ)‖² | 곡률 억제 | GeoRT L_flat |
| L_traj | D_traj에서 Σ_t ReLU(−Δq_t · Δq_{t+1}) | 접근 중 관절이 갔다 돌아오지 않게 (R9) | 신규 |
| L_lip | Π_layer softplus(c_l) | Lipschitz 상한 (R2) | Liu 2022 |

**학습 순서 (비볼록 가지가 섞이는 것 방지)**
1. 잔차 0에서 시작한다(base 가지).
2. L_base + L_col + L_flat + L_lip만으로 1 epoch.
3. 핀치 항(L_gap, L_area, L_face)의 가중치를 0 → 목표값으로 서서히 올린다(continuation).
4. 가중치 범위는 GeoRT처럼 자릿수 단위로 잡고, 6장 벤치로 고른다.

### 4.6 실행 통합

- `retarget/learned_map.py`: numpy 순전파 + base. `Reading → ndarray(16)`이라 `session.make_retargeter`에 `learned` 방법으로 추가하면 뷰어 `M`, 시퀀스 벤치, `leap_manus`에서 바로 쓸 수 있다.
- 설정: `config/manus_leap.yaml`의 `learned_map: {enabled: false, weights: ...}`. **기본 꺼짐이고, 끄면 지금 출력과 같다.**
- 가중치 파일에는 학습 설정, 데이터 해시, base 버전을 같이 저장한다(재현성).

## 5. 필요한 것

| 분류 | 항목 | 상태 |
|---|---|---|
| 소프트웨어 | torch (GPU 서버 `user_pc/.venv`에만, User PC는 numpy만) | 설치 필요 |
| 코드 | `retarget/learned/`: `fk_torch.py`, `sensors_torch.py`, `spheres.py`(구 근사 생성 + 검증), `features.py`(numpy, torch 공용 정의), `data.py`, `losses.py`, `train.py` | 신규 |
| 코드 | `retarget/learned_map.py`(실행), `sim/session.py`에 방법 추가 | 신규 |
| 테스트 | FK torch = numpy, 특징 torch = numpy, 상태 없음(같은 입력을 순서 바꿔 넣으면 같은 출력), 꺼짐 = 기존 출력 | 신규 |
| 평가 | 강한 경로 의존 테스트, 두 센서 하중 비율, 활성 영역 접촉, `rev` | 일부 신규 (6.1) |
| 데이터 | 실물 Manus 녹화 5–10분 + 손가락별 핀치 앵커 | **하드웨어 세션 필요** |
| 실물 확인 | 아래 7장 | 하드웨어 세션 필요 |
| GPU | 학습은 분 단위(GeoRT 3–5분 기준). 공용 PRO 6000의 VRAM 수 GB | 사용 가능 |

### 단계와 예상 기간

| 단계 | 내용 | 기간 | 완료 조건 |
|---|---|---|---|
| 0 | 평가 기준 고정, 기준선 수치(`ik`, `gp_affine_nomid`, offset 20/0) | 0.5–1일 | 6장 표가 채워짐 |
| 1 | torch FK, 센서, 구 충돌 + 검증 테스트 | 1–2일 | FK 1e-6 m, 충돌 false negative < 1% |
| 2 | 데이터 생성기 (D_play, D_pinch, D_traj, D_aug) | 1일 | 분포 시각화 |
| 3 | 손실과 학습 (B1 먼저) | 2–3일 | 운동학 벤치에서 R1, R2, R5, R6, R9 |
| 4 | 물리 벤치, 장갑 오차, B2 비교 | 1–2일 | R3, R4, R7, R8, R10 |
| 5 | 실물 녹화로 재학습·검증 → 실기 | 하드웨어 일정 | 실물 핀치에서 두 센서 하중 |

## 6. 평가

### 6.1 새로 추가할 테스트
- **강한 경로 의존**: 같은 최종 자세(fist, key_pinch, pinch_index)에 서로 다른 경로로 도착시킨다. 경로는 직행, 핀치 근처를 스쳐서 가기, 다른 핀치에서 가기다. 최종 명령의 최대 차이를 본다. (12/09 초안의 "production fist 22–24°"는 `ik`와 `offset`을 비교한 값이라 틀렸다. 같은 방법끼리는 0.2° 이하다.)
- **두 센서 하중 비율**: 핀치 유지 구간에서 두 tip 센서 Fz가 모두 0.5 N을 넘는 tick의 비율.
- **활성 영역 접촉**: MuJoCo 접촉점을 센서 좌표로 옮겨서 활성 영역 안인지 본다.

### 6.2 비교 대상
`ik`(production), `gp_affine_nomid`, offset 20/0, `learned_B1`, `learned_B2`. 시퀀스 벤치, `approach_naturalness`, 6.1의 테스트를 같은 표에 넣는다.

## 7. 실물에서 확인할 것 (학습 전제)

- Manus `X/DIP` 노드가 실제로 끝마디 관절인지 (특징 φ와 `tip_gate`)
- Manus가 잰 손가락별 핀치 간격 `d_f^contact` (앵커)
- Paxini tip 센서의 실제 법선과 장착 각도 (CAD 값과 비교)
- 엄지 12번과 손바닥 하우징이 간섭하는 각도 (CAD 113–117°)
- 실기 위치 제어 강성 → L_gap의 k (press 깊이 → 힘)

## 8. 위험과 대응

| 위험 | 대응 |
|---|---|
| 가짜 손과 실물 장갑의 차이 (핀치 오차, 노드 잡음) | D_aug, 사람별 앵커 `d_f^contact`, D_real로 미세 조정, AnyDexRT식 핀치 분류기 |
| 비볼록 가지가 평균나서 중간 자세가 됨 | 잔차 0 초기화로 base 가지 유지, Δmax 제한, continuation |
| 손실 가중치가 많음 | 기준 손실은 L_base, L_gap, L_col 셋. 나머지는 R-지표가 실패할 때만 켠다 |
| 구 근사 오차 | MuJoCo 대조 테스트, 여유 m = 1–2 mm |
| 시뮬 접촉력이 작음 (kp 3) | 힘 기준은 "두 센서 > 0.5 N"으로 낮게 둔다. k는 실기에서 다시 맞춘다 |
| 학습 맵이 데이터 밖에서 이상하게 동작 | tanh·Δmax로 base에서 벗어나는 양이 제한된다. 특징 범위 밖이면 잔차를 줄이는 옵션(ResPilot의 "멀면 base") |

## 9. 열린 질문

1. 면 허용각 θ_tol: 45°로 시작해도 되는지. Paxini 돔이 비스듬한 접촉에서도 법선력을 충분히 재는지는 실물에서 확인이 필요하다.
2. 더 쥐기(squeeze)를 맵이 맡을지(L_gap의 k항), 아니면 접촉 직전까지만 맡고 힘은 별도 채널로 둘지. precontact는 엄지가 말리면서 접촉점이 미끄러지는 문제(38–54 mm)를 latch로 막았다. 상태 없는 맵에서는 L_area가 그 역할을 해야 한다.
3. ring: face-to-face는 기구학상 어려우니 "활성 영역 접촉"만 목표로 할지.

## 9. First results (2026-12-09, sim, fake hand, V7)

Bench: `python -m leap_teleop.sim.bench` (kinematic + `sequence` physics; `--jitter N` adds N
random variants per pinch: fingers +-8 deg, thumb preference +-5 deg, operator touching).

| method | path dep | rev max | thumb peak/p99 deg/s | rho i/m/r | both-loaded i/m/tripod/r (nominal) | both-loaded (jitter, 10 each) i/m/r/tripod |
|---|---|---|---|---|---|---|
| ik | 0.2 | 5.73 | 537/253 | .89/.34/.51 | 1/0/0/0 | .4/0/0/0 |
| gp_affine_nomid | 0 | 3.45 | 219/206 | .83/.83/.94 | 1/1/1/1 | .2/.1/.1/0 |
| learned v5 | 0 | 5.45 | 230/203 | .93/.93/.92 | 0/.54/1/.9 | .2/.2/.1/.1 |
| learned v7 (+first) | 0 | 9.97 | 278/219 | .95/.86/.91 | 0/1/.27/0 | .2/0/0/0 |

What holds: stateless (path dependence 0), aperture tracking improves (rho >= 0.92 on all
three), thumb speed at the gp level, face angle down to 35-50 deg on index/middle/tripod.
Kinematic gap error on intended pinches (median, dome surfaces): base 35-49 mm -> 1-5 mm.

What does not yet: the physics pinch. The kinematic dome gap says "pressed 3 mm" but in
physics the index dome meets the thumb *housing* first and the thumb sensor stays < 0.5 N
(`pinch_index` 0 in every learned version). The housing proxy (`first` loss) does not fix it:
it reports gp's pinches, which load both sensors in physics, as violations too, so it is
switched off (weight 0). Also: both methods fail most jittered pinches - nominal-gesture
results overstate both.

Next: (1) calibrate the dome/housing proxy against MuJoCo contacts (which geom touches first),
or a short MuJoCo-in-the-loop fine-tune on the pinch set; (2) jittered pinches as the main
acceptance metric; (3) signed normal-distance squeeze term; (4) B2 base. Defaults unchanged
(`thumb_face.enabled: false`, method `learned` is opt-in via `LEAP_LEARNED_WEIGHTS`).

## 10. Proxy calibration against MuJoCo (2026-12-12, option a)

Tool: `python -m leap_teleop.learned.contact_probe out.json` (physics pinch runs, nominal +
jittered: contact force per geom pair, MuJoCo exact distances, sensor Fz, end pose, command).

Findings:
1. **Not housing-first for index/middle.** In learned pinch_index failures the force does go
   sensor-to-sensor (up to 3.5 N), but the index dome meets the *rim* of the thumb sensor: the
   contact normal is 75-83 deg off the thumb sensor's vendor z, so the thumb taxels read
   Fz ~ 0 (`sim/tactile.py` reads force along vendor z). gp's loading pinches: thumb 18 deg,
   index 44 deg.
2. **Contact geometry was read at the wrong pose.** The pinch terms (contact point, taxel
   distance, the old `first` margin) were evaluated at the command, which overlaps the domes by
   ~3 mm; there the closest sphere pairs can lie on the far side of the thin sensor (gp's
   command gives cos -0.4 / -0.99 though it loads both sensors). That is why `first` flagged gp.
3. **Proxy bias:** proxy dome gap ~ MuJoCo + 1.0-1.4 mm (inscribed spheres) -> `TOUCH_MM = 1.0`.
4. Fix in the proxy: `touch_pose` = first touch on the line from the open-hand command to the
   command (bisection); `touch_terms` read there: cos(contact normal, vendor z) per sensor,
   taxel distance, and `slide` (press displacement tangential / normal). On gp's pinches the
   touch-pose cos matches MuJoCo (index .91/.65 vs .96/.69, tripod .90/.67 vs .98/.69;
   `test_touch_pose_contact_normal_matches_mujoco`). Gradient projection instead pushes the
   finger through the sensor (cos -1) - do not use it.
5. **Still not predictive enough to train on.** Trained with cos (>= cos 50 deg) and slide
   losses (v8): training cos loss 0.15 but physics unchanged (jitter both .2/.1/.1/.1, nominal
   index 0). Remaining modes in the probe: (i) touching with good cos but too little press
   (0.2-0.8 N), (ii) the finger sensor loaded 3-6 N while the thumb reads 0 although the
   touch-pose cos says 0.7 (sliding during the press the kinematic proxy does not capture),
   (iii) tripod: the index sensor hits the thumb's TPU tip (housing-first is real there).

Conclusion: a kinematic proxy gets the contact direction right at first touch but not what
the press does afterwards. Next: (b) MuJoCo in the loop on the pinch set (or a surrogate of
"both sensors > 0.5 N" fitted on probe runs), keeping the touch-pose terms as a prior.
