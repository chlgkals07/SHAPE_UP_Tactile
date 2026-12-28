# 녹화기 사용법과 테스트 방법

`recorder/` 의 `tactile-rec` 프로그램을 설치하고, 실물 없이 돌려 보고, 현장에서 확인하고, 데이터셋으로 변환하는 순서다.
구조, 시간 맞추기의 근거, control hub 와의 연결, 리뷰 뒤 바뀐 것, 실물 시험 순서는 [`control_hub_and_recorder_overview.html`](control_hub_and_recorder_overview.html) 에 있다 (11/14 의 [`2026-11-14-recorder-design.html`](2026-11-14-recorder-design.html) 은 그 전 검토 문서다).

실물로 확인하지 않은 부분에는 **[현장 미검증]** 표시가 있다. 5절의 체크리스트가 그 확인 절차다.

## 1. 설치

### User PC (녹화하는 PC)

```bash
cd ~/Projects/SHAPE_UP_Tactile/recorder
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[ui]'                    # 녹화기 + 웹 UI
pip install -e '.[arm,tactile,camera]'    # 실제 장치용: zenoh-ros2-sdk, pyserial, pyrealsense2
pip install -e ../third_party/paxini      # Paxini SDK
pip install -e '.[viz]'                   # 선택: Rerun 재생
```

- `zenoh-ros2-sdk` 는 처음 실행할 때 메시지 정의를 git 에서 내려받는다. **첫 실행은 인터넷이 되는 상태에서** 한다.
- 이 venv 는 ROS 와 무관하다. 셸에 ROS 환경이 올라와 있어서 Python 이 섞이면 명령 앞에 `env -u PYTHONPATH` 를 붙인다.
- 버전을 맞춰 설치하려면 `uv sync --extra ui --extra arm --extra tactile --extra camera` 를 쓴다. `uv.lock` 에 고정된 버전과 `.python-version`(3.12)을 따른다. Paxini SDK 는 그 뒤에 `uv pip install -e ../third_party/paxini` 로 넣는다.
- `leap_teleop` 은 지금처럼 자기 환경에서 돌린다. 녹화기와 같은 venv 일 필요가 없다.

### 학습 서버 (변환하는 PC)

openpi 환경 안에서 녹화기를 추가로 설치한다. `lerobot` 은 openpi 가 고정한 버전을 그대로 쓴다.

```bash
cd <레포>/recorder
pip install -e .          # openpi 환경이 활성화된 상태에서
```

## 2. 실물 없이 돌려 보기

모든 장치가 가짜 신호를 내는 설정이 들어 있다. UI, 녹화, 변환까지 그대로 동작한다.

```bash
cd recorder
tactile-rec record --config config/rig.fake.yaml
# 브라우저에서 http://localhost:8800
```

- 4초마다 촉각·모터 전류·카메라 밝기가 동시에 튄다. 시간이 맞는지 눈으로 볼 수 있다.
- `Space` 로 시작, 다시 `Space` 로 정지, `S` 로 성공 저장. 결과는 `recorder/data_fake/` 에 쌓인다.
- 화면 없이 자동으로 찍어 보려면: `tactile-rec record --config config/rig.fake.yaml --ui none --auto 9 --episodes 2`

찍은 것을 확인하고 변환까지 해 본다.

```bash
tactile-rec inspect data_fake                       # 에피소드별 스트림 개수, Hz, 최대 공백
tactile-rec tap data_fake/demo_task/*/ep_0001       # 스트림 간 시간 차이
tactile-rec replay data_fake/demo_task/*/ep_0001    # Rerun 뷰어
tactile-rec convert --config config/rig.fake.yaml --in data_fake/demo_task \
    --out /tmp/demo_npz --format npz                # lerobot 없이 되는 변환
```

시험과 코드 검사:

```bash
pip install -e '.[dev]'
env -u PYTHONPATH python -m pytest -q     # 녹화기 시험
ruff check src tests
cd ../user_pc && env -u PYTHONPATH python -m pytest -q   # 텔레옵 시험 (싱크 포함)
```

## 3. 설정 파일

`config/rig.example.yaml` 을 `config/rig.yaml` 로 복사해서 쓴다. 틀린 키나 없는 스트림 이름은 실행할 때 바로 오류로 나온다.

| 항목 | 뜻 |
|---|---|
| `rig.mount` | 장착 모드. 지금은 순정 장착인 `stock`. `wrist_flip` 과 순정 장착 데이터는 한 데이터셋으로 변환되지 않는다 |
| `data_root` | 에피소드가 쌓이는 곳. `--root` 로 덮어쓸 수 있다 |
| `session` | 태스크 이름(폴더 이름), 태스크 문장, 수집자. `--task`, `--text`, `--operator` 또는 UI 설정 페이지에서 바꾼다 |
| `streams.*.hz` | 기대 Hz. 이 값의 80% 아래면 "느림", 3주기 이상 조용하면 "끊김" |
| `streams.*.required` | `false` 면 없어도 녹화가 시작된다 (글러브, 아직 안 단 외부 카메라) |
| `streams.tactile_*.places` | 보드가 보고하는 모듈 이름 → 손의 위치(`index_tip` 등). 실제와 다르면 그 스트림은 오류로 멈춘다 |
| `streams.cam_*.rotation_deg` | 저장된 프레임을 바로 세우는 시계 방향 회전. 원본은 회전 없이 저장된다 |
| `dataset.time` | 스트림별로 어떤 시각으로 맞출지: `recv`, `src`, `respread` |
| `dataset.latency_ms` | 스트림별 지연 보정. 5절의 실측 뒤에 채운다 |

현장에서 맞춰야 하는 값 (**[현장 미검증]**): 팔 스트림의 `hz`, 촉각 `places`, 손목 카메라 `rotation_deg` (90 또는 270), 외부 카메라 `serial`.

- RealSense 가 둘 이상이면 모든 카메라에 `serial` 을 적어야 한다. 비우면 먼저 잡히는 카메라(손목 카메라일 수 있다)를 열기 때문에 설정 로드에서 멈춘다. 예시 설정의 `cam_ext` 는 주석으로 두었다. 외부 카메라를 달면 시리얼을 채우고 주석을 푼다.
- 녹화기는 스트림 상태가 바뀔 때마다 `[tactile-rec] stream <이름>: <상태> (<메시지>)` 한 줄을 출력한다 (웹 UI, `--ui none`). control hub 가 이 줄을 읽어 해당 장치 칸에 표시한다.

## 4. 녹화

### 실행 순서

1. Robot PC: `zenohd` 와 순정 기준 팔 bringup(`omy_ai_pose3`)을 띄운다.
2. User PC: Manus 노드를 띄운다.
3. User PC: 텔레옵에 옵션 하나를 추가한다.

   ```bash
   leap-teleop --source manus ... --record-udp
   ```

   `--record-udp` 는 틱마다 손·글러브 값을 `127.0.0.1:47800` 으로 보낸다. 받는 쪽이 없어도 텔레옵에는 영향이 없다.
4. User PC: **`realsense2_camera` ROS 노드는 끈다.** 녹화기가 카메라를 직접 연다. 둘이 동시에 같은 카메라를 열 수 없다.
5. User PC: 녹화기를 띄운다.

   ```bash
   cd recorder && source .venv/bin/activate
   tactile-rec record --config config/rig.yaml --task pick_cup --text "Pick up the cup" --operator hamin
   ```

6. 브라우저에서 `http://localhost:8800`. 기본은 이 PC에서만 열린다. 태블릿에서 쓰려면 `--host 0.0.0.0` 을 붙여 띄우고 `http://<User PC 주소>:8800` 으로 연다. 로그인이 없으므로 믿을 수 있는 네트워크에서만 한다.

### 화면에서 하는 일

| 상태 | 키 | 동작 |
|---|---|---|
| 대기 | `Space` | 녹화 시작. 점검에 걸리면 이유가 나오고 시작되지 않는다 |
| 대기 | `Z` | 촉각 영점 보정. 손에 아무것도 닿지 않은 상태에서 한다. 보드별로 완료 / 실패가 나온다 |
| 녹화 중 | `Space` | 정지 |
| 녹화 중 | `M` | 표시 남기기 (예: 접촉 시작) |
| 녹화 중, 검토 | `D` 두 번 (3초 안) | 버리기. 같은 번호로 다시 찍는다. 한 번만 누르면 버리지 않는다 |
| 녹화 중이 아닐 때 | `R` | 팔을 pose_3 로 복귀 (control hub 안에서만). 확인 창에서 승인해야 움직인다. [control_hub_usage.md](control_hub_usage.md) 참고 |
| 검토 | `S` / `F` | 성공으로 저장 / 실패로 저장 |

- 시작 전 점검은 필수 스트림이 모두 정상인지, 텔레옵이 `live` 인지, 디스크 여유가 있는지를 본다.
- 녹화 중에 센서가 끊기면 소리가 세 번 나고 그 에피소드에 표시가 남는다. 검토 화면이 "확인 필요"가 된다. 다시 찍는 것을 권한다.
- 검토 화면의 판정: 끊김, 쓰기 실패, 저장 못 한 프레임, 1% 넘게 빠진 스트림, 영점 실패, 강제 시작, 디스크 부족이 있으면 "확인 필요", 없으면 "정상"이다. 영점을 안 한 것과 잘못된 값의 수는 참고로만 나온다. 저장을 막지는 않는다.
- 정상 스트림은 한 줄로 접히고, 문제가 생기면 표가 저절로 펼쳐진다. 손 관절 막대와 단축키도 접혀 있다.
- 설정에서 목표 에피소드 수를 적으면 위에 "성공 37 / 50"처럼 나온다 (그 브라우저에만 저장).
- 영점 보정은 보드의 응답을 `record.zero_timeout_s`(기본 3초)까지 기다린다. 실패하면 이유가 나오고, 센서 페이지의 "영점 보정" 칸에 마지막 결과가 남는다. 에피소드마다 그때의 영점 결과와 시각이 `episode.json` 의 `tactile_zero` 에 들어간다. 영점 직후에 녹화를 시작하면 촉각은 영점 이후 샘플부터 기록된다 (그 전은 기준이 다르다). 영점이 진행되는 동안에는 녹화를 시작할 수 없고, 시간이 넘은 요청은 취소되어 나중에 실행되지 않는다.
- 센서 페이지의 "버린 것"은 도착했지만 쓰지 못한 값의 수다 (잘못된 패킷·프레임·메시지, 보드 오류 코드, 기록 실패). 정상 값이 하나도 없이 잘못된 값만 오면 스트림이 "없음"이 아니라 "오류"가 되고 이유가 보인다. 에피소드 동안의 수는 `episode.json` 의 `streams.<이름>.counters` 에 들어가고 검토 화면에 나온다.
- 녹화 중에 디스크 여유가 `record.min_free_gb` 아래로 내려가면 자동으로 멈추고 검토로 간다 (강제 시작으로 이미 부족한 채 시작했으면 멈추지 않는다).
- 터미널로 쓰려면 `--ui terminal`. 키는 같고, 강제 시작은 `!` 다.

### 저장되는 곳

```text
<data_root>/pick_cup/2026-11-20_1430_hamin/ep_0001/
```

태스크나 수집자를 바꾸면 새 세션 폴더가 만들어진다.

### 저장하지 않은 에피소드 (`ep_NNNN.tmp`)

녹화한 것은 `D`(버리기)를 누를 때만 지워진다. 그 밖의 경우에는 `ep_NNNN.tmp` 폴더에 남는다.

| 경우 | 남는 것 |
|---|---|
| 녹화 중에 프로그램을 껐다 (Ctrl+C, `kill`, 터미널·tmux 창 닫기, control hub 의 끄기·강제 종료) | 그 순간까지 전부. 에피소드를 멈춘 뒤 끝난다 |
| 검토 화면에서 저장하지 않고 껐다 | 전부 |
| 녹화 중에 프로그램이 죽었다 (`kill -9`, 정전, 충돌) | 마지막으로 디스크에 쓴 데까지. 최대 `record.flush_s`(기본 5초)를 잃는다 |
| 스트림 하나를 쓰지 못했다 (디스크 가득, 드라이브 빠짐) | 나머지 스트림 전부. 검토 화면에 "쓰기 실패"로 보인다 |

- 브라우저 탭(카메라 미리보기)이 열려 있어도 Ctrl+C 한 번에 끝난다. 열린 연결은 `ui.shutdown_timeout_s`(기본 2초)만 기다린다.
- 녹화 중에는 `record.flush_s` 초마다 `ep_NNNN.tmp/parts/` 에 조각 파일을 쓰고, 정지할 때 스트림당 `.npz` 하나로 합친다.
- 남은 에피소드는 **에피소드 페이지**에 "미저장"으로 보인다. "성공으로 저장" / "실패로 저장"을 누르면 번호 그대로 `ep_NNNN` 이 되고, "삭제"로 지운다.
- 죽어서 끊긴 에피소드는 저장할 때 조각을 합쳐 복구하며 `flags.recovered` 가 붙는다. 이미 완성된 `.npz` 가 있으면 그것을 쓰고, 읽을 수 없으면 `.damaged` 로 옮긴 뒤 조각으로 복구한다.
- `flags.recovered` 나 `flags.write_errors` 가 있는 에피소드는 변환에서 기본으로 제외된다 (`--include-flagged` 로 포함).

## 5. 현장 테스트 체크리스트

실물이 준비되면 이 순서대로 한다. 각 단계는 앞 단계가 통과해야 의미가 있다.
결과는 `docs/field-test/YYYY-MM-DD-results.md` 에 숫자와 함께 적는다.

### 5.1 장치별 확인 (녹화기 전체를 띄우기 전에)

`check` 는 스트림 하나만 몇 초 돌리고 Hz, 간격, 빠진 수, 마지막 값을 보여 준다.

| 순서 | 명령 | 볼 것 | 통과 기준 |
|---|---|---|---|
| 1 | `tactile-rec check hand --config config/rig.yaml` | 텔레옵이 `--record-udp` 로 돌고 있을 때 | 약 50 Hz, `delay_ms` 중앙값 1 ms 안팎 |
| 2 | `tactile-rec check glove --config config/rig.yaml` | `nodes` 개수, `meta.node_names` | 약 50 Hz, 노드 이름이 나옴 |
| 3 | `tactile-rec check arm_state --config config/rig.yaml` | **[현장 미검증]** SDK 로 Jazzy 토픽 수신 | 값이 오고 Hz 가 측정됨 → 그 값을 설정의 `hz` 에 넣는다 |
| 4 | `tactile-rec check arm_action --config config/rig.yaml` | **[현장 미검증]** 리더를 움직이는 동안 | 값이 오고 `source_stamps` 가 있는지 확인 |
| 5 | `tactile-rec check tactile_a --config config/rig.yaml` | **[현장 미검증]** 센서 4개 동시 스트림 | Hz 측정, `missed` 0, `meta.layout` 의 모듈이 실제 배선과 같음 |
| 5b | `tactile-rec check tactile_b --config config/rig.yaml` | **[현장 미검증]** 두 번째 보드 | 5 와 같음 |
| 6 | `tactile-rec check cam_wrist --config config/rig.yaml` | **[현장 미검증]** `ts_domain`, `meta.usb` | 설정 fps 유지. `ts_domain` 이 0 이면 프레임 시각을 못 쓰므로 `dataset.time` 을 `recv` 로 둔다 |
| 6b | `tactile-rec check cam_ext --config config/rig.yaml` | **[현장 미검증]** 외부 카메라를 달고 `rig.yaml` 에 넣은 뒤 | `meta.serial`, `model` 이 외부 카메라의 것 |

막혔을 때:

- **3, 4 가 "open failed"**: `router` 주소와 `domain_id` 확인. 메시지 정의를 못 받은 것이면 인터넷 연결 후 다시 실행.
- **3, 4 가 연결은 되는데 0개**: SDK 가 만드는 키가 Robot PC 와 안 맞는 것이다. 이 경우 Robot PC 컨테이너에 중계 노드를 두는 쪽으로 바꾼다 (`streams/arm_zenoh.py` 한 파일만 교체).
- **5 가 "board modules do not match"**: 메시지에 실제 모듈 이름이 나온다. 설정의 `places` 를 그에 맞춘다.
- **6 이 "open failed"**: ROS 카메라 노드가 켜져 있거나 `serial` 이 틀렸다.

### 5.2 전체 띄우기와 짧은 녹화

1. `tactile-rec record --config config/rig.yaml` 로 띄우고 센서 페이지에서 모든 스트림이 "정상"인지 본다.
2. 녹화 페이지에서 손목 카메라가 바로 서 있는지 본다. 누워 있으면 `rotation_deg` 를 바꾼다 (다시 찍을 필요 없이 설정만).
3. 촉각 패널: 손가락을 하나씩 눌러서 화면의 같은 손가락·같은 마디가 반응하는지 본다. 다르면 `places` 가 틀린 것이다. 표시는 Paxini SDK 뷰어와 같은 방식이다 (힘이 클수록 진한 파랑과 큰 점, 아래는 합력 Fx / Fy / Fz). 패널 오른쪽 위 "보기 설정"의 "화살표"를 켜면 원 대신 측정점별 (Fx, Fy, Fz) 화살표(검정)와, Fz 가중 압력 중심에서 나오는 합력 Fx·Fy·Fz 화살표 3개(그래프와 같은 색)를 그린다. 끄면 원래의 원 표시로 돌아간다. 켬/끔은 브라우저마다 기억한다. 길이와 표시 하한은 `ui.taxel_arrow_mm_per_n` (기본 3), `ui.resultant_arrow_mm_per_n` (기본 1.5), `ui.arrow_deadband_n` (기본 0.15) 로 바꾼다. 화살표는 센서 좌표축 기준으로 그린다. 측정점 힘이 이 좌표계 기준인지 측정점별 표면 기준인지는 벤더 자료로 아직 확인하지 않았다 (미검증). 센서를 끌면 회전하고 두 번 누르면 원래대로 돌아온다.
4. 10초짜리 에피소드를 하나 찍고 `tactile-rec inspect <에피소드>` 로 스트림별 Hz 와 최대 공백을 본다.

### 5.3 시간 차이 실측

사건이 뚜렷한 에피소드를 따로 찍는다 (태스크 이름을 `sync_test` 처럼 구분).

1. 가만히 있다가 손가락을 빠르게 쥔다. 1초 쉬고 반복, 5회 이상. → 글러브, 손 명령, 손 위치, 카메라 움직임
2. 손끝 센서로 책상을 톡 친다. 1초 쉬고 반복, 5회 이상. → 촉각 힘, 모터 전류
3. 실행:

   ```bash
   tactile-rec tap <에피소드> --ref hand.cmd          # 쥐기 기준
   tactile-rec tap <에피소드> --ref tactile_a.force   # 톡 치기 기준
   ```

읽는 법:

- `offset` 이 `+` 면 그 스트림이 기준보다 늦게 보인다는 뜻이다. 그 값을 `dataset.latency_ms` 에 넣으면 변환 때 상쇄된다.
- **물리적으로 원래 늦는 것은 보정하지 않는다.** 명령 → 위치(모터가 따라가는 시간), 글러브 → 명령(리타게팅)은 실제 지연이다.
- 보정 대상은 같은 순간이어야 하는 쌍이다: 촉각 힘 대 모터 전류, 손 위치 대 카메라 움직임.
- `spread` 가 크면(수십 ms) 그 스트림의 지연이 일정하지 않다는 뜻이다. 값 하나로 보정되지 않으므로 원인을 먼저 본다.

### 5.4 오래 돌려 보기

10분짜리 에피소드를 하나 찍는다 (`time_limit_s: 600`).

- 센서 페이지의 Hz 추이가 평평한지, 스트림 표의 "빠짐"이 늘지 않는지 본다.
- `inspect` 에서 카메라의 `write-dropped` 가 0 인지 본다. 0 이 아니면 디스크나 CPU 가 못 따라간 것이다.
- `top` 으로 녹화기 프로세스의 메모리가 계속 늘지 않는지 본다. 숫자 스트림은 메모리에 쌓이므로 조금씩 느는 것은 정상이고, 10분에 수백 MB 를 넘으면 기록해 둔다.

### 5.5 변환과 학습 확인

1. 태스크 폴더를 학습 서버로 복사한다 (`rsync -a`).
2. 6절의 명령으로 변환하고 `*.conversion_report.json` 에서 제외된 에피소드와 이유를 본다.
3. `tactile-rec replay` 로 원본을, LeRobot 시각화로 변환 결과를 눈으로 본다.
4. openpi 쪽에 우리 키를 pi0.5 입력에 연결하는 데이터 설정을 만들고, 정규화 통계 계산과 학습 몇 스텝을 돌린다. **이 설정 파일은 아직 없다.** 첫 실제 데이터셋이 나오면 만든다.

## 6. 변환

학습 서버의 openpi 환경에서 실행한다.

```bash
tactile-rec convert --config config/rig.yaml \
    --in /data/shape_up/pick_cup \
    --out /data/lerobot/shape_up/pick_cup \
    --repo-id shape_up/pick_cup
```

| 옵션 | 뜻 |
|---|---|
| `--in` | 에피소드, 세션, 태스크 폴더, 또는 데이터 루트. 여러 개를 줄 수 있다 |
| `--format npz` | `lerobot` 없이 에피소드당 `.npz` 로 낸다. 정렬 확인용, 우리 모델 학습용 |
| `--fps` | 데이터셋 fps (기본은 설정의 30) |
| `--image-mode video` | 영상으로 저장해 용량을 줄인다. 기본 `image` 는 openpi 예제와 같은 방식이다 |
| `--include-failed` | 실패로 표시된 에피소드도 포함 |
| `--include-flagged` | 끊김이 있었거나 값이 오래된 에피소드도 포함 |
| `--overwrite` | 출력 폴더가 있으면 지우고 다시 쓴다 |

- 기본으로 제외되는 것: 실패 표시, 녹화 중 끊김, 강제 시작, 어떤 값이 150 ms 넘게 오래된 에피소드.
- `dataset.hand_action` 은 기본값이 없다. `sent` 나 `cmd` 를 반드시 적는다. 변환은 `--config` 로 준 파일의 `dataset` 을 쓰며(녹화할 때의 설정이 아니다), 보고서의 `config` 와 `dataset` 에 그 파일 경로와 값이 그대로 남는다.
- 텔레옵이 손을 놓은(`release`) 스텝이 하나라도 있는 에피소드는 기본으로 제외된다. `hold` 스텝은 제외하지 않고 보고서의 `streams.hand.mode_steps` 에 수만 적는다.
- 출력 옆에 `<출력 이름>.conversion_report.json` 이 생긴다. 에피소드마다 스텝 수, 스트림별 "가장 오래된 값(ms)", 재사용된 프레임 수, 제외 이유가 있다.
- **쓰는 환경과 읽는 환경이 같아야 한다.** `datasets` 라이브러리 4.x 로 쓴 것을 3.x 로 읽으면 실패한다. openpi 환경에서 변환하면 맞는다.

데이터셋의 키와 차원은 확정안 문서의 4절 표와 같다.

## 7. 원본을 직접 읽기

```python
from tactile_rec.convert.load import Episode
from tactile_rec.tactile import decode_payload, to_newtons

ep = Episode("/data/shape_up/pick_cup/2026-11-20_1430_hamin/ep_0001")
hand = ep.arrays("hand")                 # t_recv_ns, t_src_ns, seq, src_seq, cmd, sent, pos, vel, cur, mode
tactile = ep.arrays("tactile_a")         # payload: 보드가 보낸 바이트 그대로 (90 Hz 전부)
forces = decode_payload(tactile["payload"], ep.layout("tactile_a"))
fz = to_newtons(forces["index_tip"]["distributed"])[:, :, 2]    # (샘플 수, 52) 뉴턴
frame = ep.frame("cam_wrist", 0)         # BGR, 회전 전
```

시각은 모두 녹화 PC 의 monotonic 시계(ns)다. `episode.json` 의 `start` 에 그 시계와 벽시계의 대응이 한 쌍 들어 있다.

## 8. 문제 해결

| 증상 | 확인 |
|---|---|
| "not ready to record" | 화면의 문제 목록을 본다. 스트림이 "없음"이면 장치·텔레옵이 안 뜬 것이다 |
| `hand` 가 "없음" | 텔레옵에 `--record-udp` 가 빠졌거나 포트가 다르다 (기본 47800) |
| "teleop is not live" | 글러브가 끊겨 손이 hold / release 상태다. 텔레옵 로그를 본다 |
| 촉각 스트림이 "오류" | 센서 페이지의 메시지를 본다. 모듈 불일치면 `places`, 포트 문제면 `/dev/ttyACM*` 권한과 번호 |
| 시험이 ROS 플러그인 오류로 시작도 못 함 | `env -u PYTHONPATH` 를 붙인다 |
| 녹화 중에 꺼졌거나 저장을 못 했다 | 에피소드 페이지의 "미저장" 항목에서 저장하거나 삭제한다 (4장 "저장하지 않은 에피소드") |
| 변환이 "lerobot is not installed" | openpi 환경이 아니다. 확인만 하려면 `--format npz` |
| 영점 보정이 "실패" | 메시지를 본다. "no answer" 면 보드가 연결되지 않았거나 읽기 스레드가 다시 연결 중이다 |
| 텔레옵 쪽에 "record data is not being sent" | 텔레옵이 녹화기로 UDP 를 못 보내고 있다. 포트와 녹화기가 떠 있는지 본다 |
| 변환에서 전부 제외됨 | 보고서의 `skipped` 이유를 본다. 지연 보정을 크게 넣었으면 "오래된 값" 기준에 걸릴 수 있다 |
