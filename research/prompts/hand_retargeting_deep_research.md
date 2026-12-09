# ChatGPT Deep Research 프롬프트: 데이터 수집용 Dexterous Hand Retargeting

> 사용법: 아래 `---` 사이를 통째로 복사해 ChatGPT Deep Research에 넣는다.
> 결과가 너무 길어 잘리면 Part A(이론)와 Part B(논문)를 두 번에 나눠 돌린다.

---

# 역할
너는 dexterous manipulation과 teleoperation을 연구하는 시니어 로보틱스 연구자이자, 학부 2학년 기계공학 학생을 가르치는 지도교수다. 나는 이 분야 논문을 몇 편 읽었지만 **hand retargeting의 기초 이론은 체계적으로 공부한 적이 없다.** 그래서 이 조사는 (1) 내 지식을 기초부터 쌓고, (2) 우리 teleop을 더 좋게 만들 설계 방향을 스스로 판단할 수 있게 하는 것이 목적이다. 답을 정해주기보다 판단 근거를 줘라.

# 우리 상황 (조사의 기준점)
- **하드웨어**: Manus 데이터 장갑(SDK가 주는 손가락 관절각 약 20개 + 골격 키포인트) → **LEAP Hand V7** (16 DoF, 위치 제어 Dynamixel).
- **촉각 센서**: Paxini 센서가 각 손가락의 **끝마디(tip)와 중간 마디 패드(pad)** 에 붙어 있다. 센서가 덮는 면은 손끝 "점"이 아니라 **특정 면(pulp 쪽 표면)** 이다.
- **목적**: VLA + tactile residual RL 연구를 위한 **teleop 데이터 수집**. retargeter 자체는 촉각 신호를 입력으로 쓰지 않는다. 촉각은 나중에 policy가 쓴다.
- **retargeter에 바라는 것**
  1. 운영자 손 움직임을 **자연스럽고 충실하게** 따라간다 (특히 엄지).
  2. **부드럽다**: 사람 손이 천천히 움직이면 로봇도 천천히. 갑자기 휙 튀지 않는다.
  3. 로봇으로 옮길 때 **약간 변형해서** 핀치나 grasp 때 접촉이 **촉각 센서 면 위에** 떨어지게 유도한다.
  4. **고정된 자세로 스냅하거나 잠그면 안 된다** (pose lock, keyframe snap 금지). 어느 정도 유도는 괜찮지만 **운영자의 미세 조정이 그대로 전달**되어야 한다.
  5. 실시간 (≥ 60 Hz, 가능하면 수백 Hz).
  6. 가능하면 **학습된 요소**(learned residual, learned mapping)를 쓰고, 나중에 **다른 로봇 손**에도 적용할 수 있으면 좋다.
- **시뮬에서 이미 확인한 것** (이 내용은 다시 설명할 필요 없고, 이걸 설명하거나 해결하는 문헌을 찾아줘)
  - 손끝 위치 기반 per-frame IK는 목표가 **비볼록**이라, warm start 없이 풀면 엄지가 해 가지를 갈아타며 수천 °/s로 튄다. warm start로도 grasp 전환 시 튐이 남는다.
  - DexPilot류 projection은 같은 손 자세라도 **지나온 경로에 따라 다른 자세**를 낸다 (히스테리시스).
  - keyframe/GP처럼 라벨 자세를 보간하는 방식은 부드럽지만 라벨이 없는 곳에서 충실도가 떨어지고, 관절공간 직선 보간이 실제 경로가 아니다.
  - 최종 자세가 맞아도 **접근 경로에서 손가락끼리 충돌**해 핀치가 실패한다 (예: 엄지–약지).
  - 위치 제어 손에서 접촉 힘은 대략 "강성 × 목표 관통 깊이"라서, retargeter가 정하는 관통량이 곧 힘이 된다.
- **이미 알고 있는 논문** (다시 다루되 더 깊게, 그리고 이것 외의 문헌을 적극적으로 찾아라): DexPilot, AnyTeleop, dex-retargeting, GeoRT, AnyDexRT, ResPilot, DexForce, Reactive Diffusion Policy, DOGlove, ViHaTeleop, TopoRetarget, CARD (contact-anchored retargeting), Kinematic-Tactile Aligned retargeting, IMCopilot.

# Part A. 기초 이론 (교과서 수준으로, 생략 없이)
각 주제마다 **핵심 개념 → 수식/그림 → 우리 문제와의 연결 → 더 읽을 자료(교과서 장/튜토리얼/서베이)** 순서로 설명해줘. 내가 기초를 건너뛰지 않도록, 전제 지식이 필요하면 그것도 짧게 짚어줘.

1. **사람 손의 해부학과 기구학**: 관절과 DoF, 엄지 CMC(안장 관절)와 opposition, 손가락 간 결합(coupling), postural synergy, 사람 손 모델(MANO 등)의 파라미터화.
2. **로봇 손 기구학**: LEAP/Allegro/Shadow 등의 관절 배치, 사람 손과의 **kinematic mismatch**(링크 길이, 엄지 축 배치, DoF 수 차이), workspace 비교.
3. **Retargeting 문제의 정식화**: joint-space mapping, fingertip/keypoint position matching, vector(상대 벡터) matching, virtual object 기반, task/contact 기반. 각 목적함수의 수식과 그 가정.
4. **IK와 최적화 이론**: Jacobian, damped least squares, null-space, 관절 한계 처리, **비볼록성과 해 가지 전환(branch switching)**, warm start의 의미, 시간 정규화가 지연을 만드는 이유. "입력에 대해 연속인 해 사상(solution map)"이 언제 존재하는지에 대한 이론(예: 음함수 정리, 특이점, homotopy/continuation)이 있다면 포함.
5. **학습 기반 매핑의 이론**: amortized optimization(최적화 문제를 함수로 학습), Lipschitz 제약 네트워크(spectral normalization 등)로 출력 속도 상한 보장, cycle consistency/unsupervised correspondence, 분포 밖(OOD) 입력 문제.
6. **Grasp taxonomy와 접촉 역학**: Feix/Cutkosky taxonomy, precision vs power grasp, soft-finger contact, friction cone, 손가락 pulp 접촉, 위치 제어 손에서 힘이 생기는 원리(impedance/compliance).
7. **Teleoperation 이론**: transparency, 지연, shared autonomy/copilot의 권한 분배, 운영자 학습 효과, 햅틱 피드백의 역할.
8. **데이터 장갑 센싱**: 센서 종류(IMU/굽힘/EMF 등), 엄지 추정 오차, 캘리브레이션 방법과 운영자 간 손 크기 차이.
9. **필터링과 부드러움**: One Euro filter, 저역통과와 지연의 trade-off, 속도/가속도 제한, jerk.
10. **평가 지표**: 충실도(손끝 거리 상관, 방향 일치), 부드러움(최대 관절 속도, jerk), 핀치/grasp 성공률, 지연, 운영자 주관 평가(NASA-TLX 등), 데이터 품질 지표.

# Part B. 논문 조사 (넓게, 그러나 검증된 것만)
아래 카테고리별로 찾아줘. **2022–2026 최신 논문을 우선**하되, 각 카테고리의 고전/기초 논문도 포함해라. 목표 총 **30–50편**, 그중 우리와 가장 관련 깊은 **12–15편은 심층 카드**로.

1. 고전 hand retargeting (joint mapping, Cartesian, virtual object 기반, 시너지 기반 매핑)
2. 최적화 기반 실시간 retargeting (keypoint/vector, DexPilot 계열, 비전/VR 입력 teleop 시스템)
3. 학습 기반 retargeting (MLP mapping, residual, unsupervised/self-supervised, cross-embodiment, few-shot calibration)
4. 접촉/상호작용 인지 retargeting (contact map, interaction graph/topology, object-centric, human-object 데모 → 로봇 변환)
5. 데이터 장갑 기반 teleop 시스템 (Manus 포함 장갑 사용 사례, 캘리브레이션)
6. 촉각 센서/햅틱 피드백이 있는 dexterous teleop 시스템 (운영자에게 촉각 돌려주기, force feedback 글러브)
7. shared autonomy / copilot / assist가 있는 hand teleop
8. **다른 분야에서 가져올 아이디어**: 컴퓨터 그래픽스의 contact-aware motion retargeting, 캐릭터 손 애니메이션 retargeting, 휴머노이드 전신 motion retargeting(GMR 등)에서 쓰는 부드러움·접촉 보존 기법
9. 손 retargeting 벤치마크와 평가 방법론

# 각 논문에 대해 정리할 것
**간단 항목 (모든 논문)**: 제목, 저자, 학회/연도, arXiv·프로젝트 페이지·코드 링크, 한 줄 요약, 카테고리, 입력 장치, 로봇 손.

**심층 카드 (12–15편)**:
1. 문제 정의: 무엇을 풀려고 했나, 이전 방법의 어떤 한계를 지적했나.
2. 방법: 입력/출력, 목적함수(수식 그대로), 학습이라면 데이터·loss·네트워크 구조·학습 시간, 실시간 속도.
3. **핵심 그림**: 논문/프로젝트 페이지의 대표 figure(파이프라인, 결과)를 **이미지로 포함**하고, 이미지를 넣을 수 없으면 figure 번호와 원본 이미지 링크를 주고 그림이 무엇을 보여주는지 설명해라. 출처를 반드시 캡션에 달아라.
4. 실험과 결과: 하드웨어, task, 비교 대상, 주요 수치.
5. 한계: 저자가 밝힌 것 + 네가 보는 것 (둘을 구분해서).
6. **우리 목표와의 정렬도**: 아래 기준별로 1–5점과 한 줄 근거.
   - (a) 운영자 움직임 충실도 (b) 부드러움/튐 방지 (c) 센서 면 접촉 유도 (d) 미세 조정 보존·pose lock 없음 (e) 실시간 (f) 장갑 입력 호환 (g) 다른 손으로의 일반화 (h) 학습 요소
7. **우리가 가져다 쓸 수 있는 것**: 구체적인 아이디어, loss, 구조, 평가 방법.

# 최종 출력 구성
1. **핵심 요약** (10줄 이내): 이 분야 지형, 우리에게 가장 중요한 논문 3편, 가장 큰 빈 칸.
2. **Part A 이론 입문** (위 10개 주제)
3. **분류 지도**: 카테고리 × 연도 표 또는 도식.
4. **전체 논문 표**: 모든 논문을 한 표에 (링크, 카테고리, 입력, 로봇 손, 정렬도 총점).
5. **심층 카드** (12–15편)
6. **기준별 비교표**: 심층 카드 논문 × (a)–(h) 점수.
7. **연구 공백과 기회**: "센서 면 기준 접촉 유도 + 부드러움 보장 + 미세 조정 보존 + 다른 손 일반화"를 동시에 하는 방법이 이미 있는지, 없다면 어디가 비어 있는지. 근거 논문을 달아라.
8. **우리 teleop 설계에 대한 시사점**: 선택지 2–4개를 비교하고 각각의 trade-off. 최종 결정은 내가 할 수 있게 판단 기준을 제시해라.
9. **읽기 순서**: 입문 → 핵심 → 심화 순서로 10편 내외, 각 편에서 무엇을 중점적으로 읽을지.
10. **내가 스스로 답해봐야 할 질문** 5–10개.

# 규칙
- 출력 언어는 **한국어**, 기술 용어는 영어 원문 그대로.
- **존재를 확인한 논문만** 써라. 제목·저자·연도·링크를 실제로 확인하고, 확인하지 못한 정보는 "미확인"이라고 표시해라. 지어내지 마라.
- 논문이 **주장하는 내용**과 **너의 해석/추론**을 명확히 구분해라.
- 수치는 원문 그대로 옮기고 출처(표/그림 번호)를 달아라.
- 2026년 최신 arXiv 논문까지 찾아라. 같은 주제의 최신 후속작이 있으면 함께 적어라.
- 너무 길어지면 심층 카드의 품질을 우선하고, 간단 항목은 표로 압축해라.

---
