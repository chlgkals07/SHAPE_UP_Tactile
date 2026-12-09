# 새 세션 초기 프롬프트: Manus → LEAP V7 리타게팅 이어가기 (GPU 워크스테이션)

아래 `---` 사이를 새 세션 첫 메시지로 붙여넣는다.

---

SHAPE_UP_Tactile 저장소에서 Manus 장갑 → LEAP Hand V7(Paxini tip 센서) teleop 리타게팅 작업을 이어서 하자. 이 PC는 GPU가 있으니 MuJoCo를 실시간 뷰어로 직접 보면서 진행한다.

## 0. 준비
- 저장소의 `feat/leap-retarget-sim` 브랜치를 fetch해서 checkout하고 최신으로 맞춰줘. 작업도 이 브랜치에서 하고 push.
- 코드는 `user_pc/`. 실행은 `user_pc/`에서 `PYTHONPATH=src`. 테스트: `PYTHONPATH=src python3 -m pytest -q tests` (현재 209개 통과).
- mujoco 4.x, numpy, PIL, imageio가 필요하다. 없으면 설치 방법을 먼저 알려주고 진행.
- 먼저 `docs/simulation/leap_retarget_sim.md`의 마지막 세 섹션("엄지 IK 센서 면 정렬 항", "위치 항을 센서 면 중심으로", "센서 바닥 면끼리 마주 보게: pulp 모드")과 `user_pc/scripts/retarget_eval/README.md`를 읽어줘.

## 1. 목표
- VLA + tactile residual RL용 시연 수집 teleop. retargeter는 촉각 신호를 입력으로 쓰지 않는다.
- 운영자 손을 충실하게, 부드럽게 따라가되, 핀치할 때 엄지와 손가락의 **tip 센서 바닥 면(pulp)이 서로 마주 보고 닿도록 살짝 유도**한다.
- 금지: 고정 자세로 끌고 가기(pose lock, keyframe snap, 고정 pinch 간격), 가까운 손가락 자동 선택. 운영자가 접촉 직전에 살짝 벌리면 로봇도 바로 벌어져야 한다.
- 다른 동작(tripod, 주먹, key pinch, power)이 망가지면 안 된다.
- 학습 데이터 관점에서 가장 중요한 것: **같은 손 자세 → 같은 명령**(경로 의존 없음), 접근 경로에서 관절이 갔다 돌아오는 움직임 없음.

## 2. 지금까지 결과 (전부 시뮬, V7 CAD 센서 값 기준, 실물 미측정)
production `ManusLeapRetargeter`(`retarget/manus_leap.py`)에 `thumb_face` 블록을 추가했다. **기본 꺼짐이고, 끄면 기존 출력과 동일하다.** `target` 모드는 네 가지다.
- `tip` / `sensor`: 엄지 IK에 면 정렬 항 추가, 위치 목표를 센서 면 중심으로. 효과가 작았다.
- `pulp` (`retarget/pulp_pinch.py`): 엄지와 가까운 손가락들을 같이 최적화한다.
  - 강한 설정: n·n −0.5 수준. 다만 마지막 40 mm에서 관절이 20–37°씩 바뀌고, 방향이 뒤집히고, 경로 의존이 생기고, 엄지 IP를 젖혀서 어색했다.
  - 약한 설정(기존 명령 위에 ±15° 보정): 덜 어색하지만 정렬은 −0.2 수준.
- `offset` (현재 후보, 실시간 최적화 없음):
  - 핀치 가중치 w_f = 거리 ramp × tip_gate. tip_gate는 사람 엄지가 손가락 "끝"에 있을 때만 1이 되도록 Manus DIP 노드 거리로 계산한다.
  - 기존 엄지 IK 목표를 손가락 센서 면 중심 + 사람 엄지–손끝 벡터로 옮긴다.
  - 손가락 DIP를 30°·w, PIP를 15°·w 덜 굽힌다.
  - 운동학 n·n: 검지 −0.35, 중지 −0.55, 약지 −0.29 (기존 +0.47 / +0.67 / +0.81). 경로 의존은 0°.
  - **주의**: 물리 시뮬에서는 이 설정(DIP 30 / PIP 15)으로 면은 더 마주 보지만(검지 −0.36, 중지 −0.55) **엄지가 손가락에 닿지 못한다**(센서 간격 검지 12 mm, 중지 16 mm, 힘 0). DIP 20 / PIP 0에서는 닿았다(검지 −0.05, 힘 0.2 / 1.2 N). 손가락을 펴서 옮겨간 센서 면까지 엄지 IK가 못 따라가는 것으로 보인다. 엄지 13번이 핀치에서 하한(−27°)에 붙어 있으니 먼저 이것부터 확인할 것.
- 계산으로 확인한 사실
  - 정렬에 효과적인 관절은 **손가락 DIP(덜 굽히기)**다. 엄지 IP를 젖히는 건 역효과(하우징 간섭)다.
  - 엄지 12번 관절이 113–117°를 넘으면 thumb_pip이 손바닥 하우징에 닿는다(상한 110°).
  - 약지 face-to-face는 기구학적으로 어렵다.
- 남은 문제
  1. 기존 엄지 IK 자체가 핀치 진입 때 해 가지 점프로 튄다(537–1200°/s).
  2. tripod는 검지와 중지 센서 중심의 가운데를 노려서 엄지가 덜 닿는다.
  3. 시뮬 위치제어 강성이 낮아 접촉 힘이 작다(0.2–1.6 N).
  4. "어색함"은 아직 사람 눈으로 판단 중이다.

## 3. 먼저 할 일
1. 실시간 뷰어로 off / offset / pulp를 같은 자세에서 비교:
   `python3 -m leap_teleop.sim.viewer --hand v7 --method ik --cycle ik ik_offset ik_pulp ik_pulp_strong`
   숫자키 1–8은 동작, `M`은 방법 전환이다. 내가 보면서 어색한 지점을 말할 테니, 그때그때 offset 크기(`config/manus_leap.yaml`의 `thumb_face.dip_offset_deg`, `pip_offset_deg`, `blend_mm`)를 바꿔서 다시 띄워줘.
2. 필요하면 영상(GPU라 빠름): `python3 -m leap_teleop.sim.face_video --sequence --short --target offset` (`--strong`을 붙이면 pulp 강한 설정 칸 추가).
3. 지표: `scripts/retarget_eval/approach_naturalness.py "{'target':'offset'}"`, `kinematic_sequence.py`, `path_dependence.py`, 물리 시퀀스 `python3 -m leap_teleop.sim.sequence --methods ik ik_offset`.

## 4. 그다음: 학습/최적화
매 프레임 IK로는 한계가 보여서 학습 맵(amortized retargeting)을 설계하려 한다. 바로 구현하지 말고, 먼저 선택지를 비교하고 추천해줘. 지금 생각하는 방향:
- `q = 기존 명령(affine + 엄지 IK) + bounded residual f_θ(사람 손 자세)`. offset 모드가 f_θ = 고정 함수인 특수한 경우다.
- loss 후보:
  - 센서 접촉 위치(접촉점이 센서 활성 영역 안 / 중심 거리) 또는 면 정렬(허용 각도 포함)
  - 기존 명령에서 벗어나는 양 최소화
  - Lipschitz/매끈함(접근 경로에서 방향이 뒤집히지 않게)
  - 경로(open → 핀치 궤적) 위 하우징 충돌
  - 사람 엄지–손끝 간격 따라가기
- 데이터는 fake hand random play(`sim/human_hand.py`)와 실제 Manus 녹화(있으면). 미분 가능한 FK는 torch로 구현하고, GPU에서 학습.
- 참고 논문: GeoRT, ResPilot, DexPilot, AnyDexRT.

## 5. 규칙
- 한국어로, 핵심 요약 먼저, 단계별로. 기술 용어는 영어 그대로 써도 된다.
- 수치 계산은 SymPy 등으로 검증하고 나서 제시.
- production 기본값(`thumb_face.enabled: false`)은 내가 말하기 전에 바꾸지 마. 끈 상태에서 기존 출력과 같아야 한다(테스트 있음).
- mp4 같은 렌더 결과물은 커밋하지 마. 커밋은 `feat/leap-retarget-sim`에 하고 push.
- 실물에서 확인할 것(센서 법선과 장착 각도, 엄지 12번과 손바닥 간섭 각도, Manus `X/DIP` 노드가 실제로 끝마디 관절인지)은 따로 목록으로 관리.

---
