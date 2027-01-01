# 촉각 모델로 학습한 GeoRT식 리타게팅 (2026-12-31, 시뮬에서만 확인)

실물 미검증. `leap_manus --thumb geort` (Control Hub: "geoRT: 촉각으로 학습한 핀치")로 켠다. 기본값은 그대로 `--thumb ik`. 가중치는 `assets/geort/geort.npz`, 실행에는 numpy만 쓴다. `learned_retarget_design.md`(12월, 가짜 손)의 후속.

## 구조
- 맵 (`retarget/geort_map.py`): 핀치에서 멀면 `base + 보정`, 가까워지면 네트워크가 내는 핀치 자세로 섞인다(`engagement`).
- 경로 (`PinchPath`): 핀치 모양을 MCP 40도 / 엄지 28도 벌린 채 먼저 잡고, 맞물려 닫는다. 닫는 정도는 조작자 간격(20 -> 8 mm)을 따른다.
- 촉각 모델 (`learned/tactile_model.py`): 명령 16개 -> 손끝 4개 센서의 Fz. 물리(실측 모터 게인, 550 mA)로 눌러 본 데이터로 학습.
- 학습 (`learned/train_geort.py --bank`): 맵의 핀치를 물리로 실행 -> 촉각 데이터에 추가 -> 촉각 모델 재학습 -> 그 모델을 통해 맵 학습, 5회 반복.
- 힘은 고정값이 아니라 조작자 간격의 함수(8 mm에서 0.6 N, 1 mm 더 오므릴 때마다 +0.2 N, 상한 1.8 N).
- 촉각은 학습에만 쓴다. 실행 입력이 아니다. 데이터 파일은 `(q, fz)` 뿐이라 실물 기록으로 바꾸거나 덧붙일 수 있다.

## 실물 첫 시험
0. `control_hub/config/hub.yaml`은 각 PC의 복사본이라 pull만으로는 메뉴가 생기지 않는다. `hub.example.yaml`의 `id: geort` 한 줄을 `leap_manus.flags`에 넣고 "설정 다시 읽기"를 누른다.
1. Control Hub `leap_manus`에서 dry-run + geoRT로 켜고 로그에 `learned part is off`가 없는지 본다(글러브 노드가 안 오면 학습 부분이 꺼지고 base만 남는다).
2. 전류 350 mA, kp 600, 물체 없이: 편 손 -> 검지 / 중지 / 약지 핀치를 1초 이상 천천히 -> 주먹.
3. 손끝 Fz와 명령을 녹화한다. `(q, fz)`로 시뮬 촉각 데이터를 대체하거나 보강할 수 있다.

## 학습과 시뮬 (user_pc/, mujoco + torch)
    PYTHONPATH=src python3 -c "from leap_teleop.learned.geometry import build_collision; build_collision(device='cuda')"
    PYTHONPATH=src python3 -m leap_teleop.learned.tactile_bank --out learned_out/touch_bank.npz
    PYTHONPATH=src python3 -m leap_teleop.learned.train_geort TAKES --bank learned_out/touch_bank.npz --out learned_out/geort.npz
    LEAP_GEORT_WEIGHTS=learned_out/geort.npz PYTHONPATH=src python3 -m leap_teleop.sim.glove_replay TAKES --from-open --real-motors 550 --methods thumb_hybrid geort

## 결과 (실측 모터 게인, 학습에서 뺀 녹화, 2-fold)
| | hybrid | 이전 geort (v8) | 촉각 학습 (t6) |
|---|---|---|---|
| 맨손 핀치, 두 센서 > 0.5 N | 5/33 | 0/33 | 19/33 |
| 검지 / 중지 / 약지 | 3 / 2 / 0 | 0 / 0 / 0 | 10 / 5 / 4 (17 / 11 / 5 중) |
| 아예 안 닿음 | 11 | 6 | 8 |
| 엄지 속도 max deg/s | 679 | 704 | 130 |
| 물체 핀치 80회 (`pinch_bench`), 필요한 센서 모두 | 53% | - | 85% |
| 당길 때 60 mm 넘게 놓침 | 38% | - | 16% |
| 여섯 방향 모두 25 mm / 45도 안 (원래 기준) | 20% | - | 17% |
| 〃 + 센서 모두 (`good`) | 16% | - | 14% |

350 mA: hybrid 5/33, 촉각 학습 18/33. 벤치의 센 게인: 18/33 (hybrid 9/33). 11/17 녹화(다른 날, 40개 전체로 학습한 최종 모델): 0/9 -> 3/9.
시도한 순서(33개 중): t3 21, t5 19, t6 19, t7 17. 차이는 잡음 수준이고, 물체 결과로 t6 설정을 골랐다(이 선택에 채점 데이터를 썼다).
"60 mm 놓침"은 원래 기준이 45도 회전 근처에서 갈려 나중에 추가한 지표다.

2026-12-29 main 의 `thumb_oppose.py` 변경(de03cea)을 합친 뒤 같은 채점: hybrid 5/33 -> 1/33, geort는 19/33 그대로.
가중치는 학습 때의 base에 맞춰져 있어서 그 엄지 계산을 `geort_map.py`에 고정했다(새 계산을 그대로 쓰면 17/33). 위 표의 hybrid는 합치기 전 값이다.

## 알아낸 것
- 기존 벤치 게인은 실측의 약 4배다. 그 게인에서 고른 핀치 자세 100개는 실측 게인에서 하나도 0.5 N을 넘지 못했다.
- 깊이 눌러도(7 -> 21 mm) 힘은 늘지 않는다. 접촉 법선을 따라 `K^-1 J^T f` 로 눌러야 하고, 약 2 N부터는 둥근 센서끼리 미끄러진다.
- 같은 최종 자세라도 편 손에서 직행하면 5% 미만, 40도 벌린 모양에서 닫으면 85-90% 눌린다. 정지 시험만 보면 100%로 속는다.
- 센서 면이 마주 보지 않으면 물체가 돈다(`opposition`).

## 남은 문제
- 0.5초 안팎의 빠른 핀치는 놓친다: 모양 잡기 + 닫기에 약 0.7초(120 deg/s 제한).
- tripod: 맨손에서는 검지가 닿지 않는다. 물체로는 세 센서가 모두 닿는 비율 0 -> 50% (8회).
- 두 점으로 쥔 물체는 손 안에서 45-55도 돈다.
- 컵/병 쥐기(`glove_grasp`)는 hybrid와 비슷하다. 이 학습은 핀치만 다룬다.
- 사람 간격과 로봇 간격의 상관은 조금 낮다(약지 0.12 -> 0.01, 11/17 검지 0.81 -> 0.52): 벌리는 폭이 사람보다 크다.
