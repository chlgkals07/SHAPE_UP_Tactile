# 현장 PC 설정 checklist: D435i 추가와 모델 서버 (π0.5, GR00T N1.7, FTP-1)

[PR #4](https://github.com/chlgkals07/SHAPE_UP_Tactile/pull/4)를 합친 뒤 **User PC(RTX 5080)** 에서 할 일이다. 위에서부터 순서대로 한다.
결과는 `docs/field-test/YYYY-MM-DD-results.md` 에 이 문서의 번호 그대로 남긴다. 적을 값은 맨 아래 표에 모아 두었다.

| # | 할 일 | 우선순위 | 로봇 필요 | 끝났다는 기준 |
|---|---|---|---|---|
| 0 | 가기 전 준비 | 꼭 | | GR00T 승인 완료, 케이블과 거치대 준비 |
| 1 | 코드와 설정 파일 갱신 | 꼭 | | 예전 설정 백업, 새 설정 검사 통과 |
| 2 | 카메라 2대 | **최우선** | | 두 대 모두 30 fps, 화면이 똑바로 섬, D435i 고정 |
| 3 | 시험 녹화 | **최우선** | 예 | 카메라 2대가 들어간 에피소드 2개 |
| 4 | 모델 환경 설치 | 꼭 | | 세 모델 환경에서 GPU 가 보임 |
| 5 | 연결 시험 (가짜 모델) | 꼭 | 예 | 실행기가 RUNNING, 감사 문제 0 |
| 6 | GR00T 메모리 확인 | 여유 | | 5080 에서 추론 성공, 최대 메모리 기록 |
| 7 | 실제 checkpoint 실행 | 학습 뒤 | 예 | dry-run 에서 정상 동작 |

**2, 3번이 최우선이다.** 카메라 구성과 위치가 정해지기 전에 모은 데이터는 다시 모아야 할 수 있다.

## 오늘 하지 않는 것

- **`runner.yaml` 의 `mode: hand` 와 "손 UDP 허용" 은 켜지 않는다.** 모델 출력으로 손을 움직이는 것은 dry-run 결과를 본 뒤에 정한다.
- 모델로 팔을 움직이는 기능은 아직 없다. 관절 범위와 속도 제한을 정한 뒤에 만든다.

---

## 0. 가기 전 준비

- [ ] PR #4 가 main 에 합쳐졌다.
- [ ] [nvidia/Cosmos-Reason2-2B](https://huggingface.co/nvidia/Cosmos-Reason2-2B) 사용 승인을 받았다. GR00T 가 이것을 내려받는다.
- [ ] [SHAPE_UP_Policy](https://github.com/sehwa118/SHAPE_UP_Policy)(private)에 접근할 수 있는 GitHub 계정이 있다.
- [ ] D435i 를 **단단히 고정할 거치대**와 USB 3 케이블.
- [ ] D405 를 User PC 까지 연결할 긴 USB 3 케이블. 12/01 에는 D405 한 대가 Robot PC 에 꽂혀 있었다. 녹화기는 User PC 에 꽂힌 카메라만 읽는다.
- [ ] 현장에서 인터넷이 된다. 모델 환경과 가중치로 수십 GB 를 받는다.

---

## 1. 코드와 설정 파일 갱신

### 1-1. 예전 설정 백업

예제 파일을 복사해 쓰는 설정(`rig.yaml`, `hub.yaml` 등)은 `git pull` 로 바뀌지 않는다.

```bash
cd ~/SHAPE_UP_Tactile && git status --short
```

- [ ] 커밋하지 않은 수정이 있으면 먼저 정리한다. 무엇인지 모르면 지우지 말고 물어본다.

```bash
mkdir -p ~/config_backup && cp -v --backup=numbered recorder/config/rig.yaml control_hub/config/hub.yaml ~/config_backup/
```

```bash
git switch main && git pull
```

### 1-2. `rig.yaml` (녹화 설정)

```bash
diff recorder/config/rig.yaml recorder/config/rig.example.yaml
```

- [ ] 현장에서 맞춘 값(카메라 시리얼, 촉각 `places`, `router`, `data_root`)은 그대로 두고 아래만 옮긴다.

| 위치 | 값 |
|---|---|
| `rig.mount` | `stock`. LEAP 이 실제로 순정 장착인지 눈으로 확인한다 |
| `streams.cam_ext` | 예제의 `cam_ext:` 부분을 그대로 추가. 시리얼은 2번에서 채운다 |
| `dataset.cameras` | `[cam_wrist, cam_ext]`. **순서도 같아야 한다** |

### 1-3. `hub.yaml` (Control Hub)

모델 서버 부분이 많이 바뀌었다. 예제를 새로 복사하고, 현장에서 고쳤던 값만 다시 넣는 편이 쉽다.

```bash
diff control_hub/config/hub.yaml control_hub/config/hub.example.yaml
```

```bash
cp control_hub/config/hub.example.yaml control_hub/config/hub.yaml
```

- [ ] 위 `diff` 에서 본 현장 값을 다시 넣었다.

```bash
cd ~/SHAPE_UP_Tactile/control_hub && source .venv/bin/activate && control-hub validate --config config/hub.yaml
```

- [ ] `정상: 프로세스 ...` 가 나온다. Hub 가 켜져 있었다면 화면에서 "설정 다시 읽기"를 누른다.

---

## 2. 카메라 2대 (최우선)

- [ ] D405(손목)와 D435i(3인칭)를 **둘 다 User PC 의 USB 3 포트**에 꽂는다. 허브는 쓰지 않는다.
- [ ] ROS 카메라 노드와 `realsense-viewer` 를 끈다. 한 카메라를 두 프로그램이 열 수 없다.

```bash
cd ~/SHAPE_UP_Tactile/recorder && source .venv/bin/activate
```

```bash
python -c "import pyrealsense2 as rs; [print(d.get_info(rs.camera_info.name), d.get_info(rs.camera_info.serial_number), 'USB', d.get_info(rs.camera_info.usb_type_descriptor)) for d in rs.context().query_devices()]"
```

- [ ] 두 대가 나오고 둘 다 `USB 3.x` 다. `2.1` 이면 케이블이나 포트를 바꾼다.
- [ ] `rig.yaml` 의 `cam_ext.serial` 에 **D435i** 시리얼을 넣었다.
- [ ] `rig.yaml` 의 `cam_wrist.serial` 이 **지금 손목에 달린 D405** 와 같다. D405 는 두 대가 있다(335122272125, 260323071625).

```bash
tactile-rec check cam_wrist --config config/rig.yaml
```

```bash
tactile-rec check cam_ext --config config/rig.yaml
```

- [ ] 둘 다 약 30 Hz 이고, `meta` 의 시리얼과 모델이 맞다.

### D435i 위치 정하기

학습 때와 실행 때의 카메라 위치가 다르면 모델이 잘 동작하지 않는다. **본 녹화를 시작한 뒤에는 옮기지 않는다.**

- [ ] 작업 공간, 물체, 손이 시작부터 끝까지 화면 안에 있다. 팔이 물체를 오래 가리지 않는다.
- [ ] 거치대를 고정했다. 손으로 건드려도 화면이 흔들리지 않는다.
- [ ] 바닥에 테이프로 위치를 표시하고, 카메라 높이와 로봇 base 까지의 거리를 쟀다.
- [ ] 거치 사진과 카메라 화면을 저장했다. 다음에 갈 때 이 화면과 비교한다.

---

## 3. 시험 녹화 (최우선)

Control Hub 의 "수집" 실행표대로 켠다. 안전 절차는 [텔레옵 가이드](../manus_teleop_guide.md)를 따른다.

- [ ] 녹화기 화면에서 두 카메라가 보인다.
- [ ] **손목 화면이 똑바로 서 있다.** `rotation_deg: 90` 은 예전 장착(`wrist_flip`) 때 정한 값이다. 누워 있거나 뒤집혔으면 `rig.yaml` 의 `cam_wrist.rotation_deg` 를 0, 90, 180, 270 중에서 바꾸고 녹화기를 다시 켠다.
- [ ] 손을 뗀 상태에서 촉각 영점(`Z`)을 잡았다. FTP-1 은 촉각을 입력으로 쓰므로, **본 녹화에서는 세션마다 빠뜨리지 않는다.**
- [ ] 센서 페이지에서 촉각 8곳이 모두 반응한다 (눌러서 확인).
- [ ] 10초짜리 에피소드를 **2개** 녹화하고 성공(`S`)으로 저장했다.

```bash
tactile-rec inspect <저장된 에피소드 폴더>
```

- [ ] `tactile_a` 가 약 90 Hz 다.
- [ ] `cam_wrist` 와 `cam_ext` 가 모두 약 30 Hz 이고 `write-dropped` 표시가 없다 (0 이면 나오지 않는다).

여기까지 통과하면 본 데이터를 모아도 된다. 변환은 4번의 π0.5 환경을 설치한 뒤에 확인한다.

---

## 4. 모델 환경 설치

```bash
nvidia-smi
```

- [ ] GPU 이름이 RTX 5080 이고, 메모리 전체 크기와 지금 쓰는 양을 적었다. 모니터가 쓰는 메모리도 빼야 한다.

```bash
df -h ~
```

- [ ] 여유 공간이 120 GB 이상이다.

```bash
sudo apt install -y ffmpeg git-lfs tmux
```

- [ ] `uv --version` 이 나온다. 없으면 [uv 설치](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone https://github.com/sehwa118/SHAPE_UP_Policy.git ~/SHAPE_UP_Policy
```

```bash
cd ~/SHAPE_UP_Policy && scripts/setup.sh pi05
```

```bash
scripts/setup.sh gr00t_n17
```

```bash
scripts/setup.sh ftp1
```

GR00T 전체 설치는 아직 해 본 적이 없다. 실패하면 마지막 30줄을 results 에 붙인다. 모델마다 따로 설치되므로 나머지는 계속 진행할 수 있다.

```bash
third_party/Isaac-GR00T/.venv/bin/hf auth login
```

- [ ] 0번에서 승인받은 Hugging Face 계정으로 로그인했다.

GPU 가 보이는지 확인한다.

```bash
scripts/run.sh pi05 -c "import jax; print(jax.devices())"
```

- [ ] `CudaDevice` 가 나온다. `CpuDevice` 면 GPU 드라이버 문제다.

```bash
scripts/run.sh gr00t_n17 -c "import torch; print(torch.cuda.get_device_name(0)); torch.ones(1).cuda()"
```

```bash
scripts/run.sh ftp1 -c "import torch; print(torch.cuda.get_device_name(0)); torch.ones(1).cuda()"
```

- [ ] 두 명령 모두 RTX 5080 이 나오고 오류가 없다.

3번에서 녹화한 에피소드를 변환해 본다.

```bash
scripts/convert_dataset.sh setup_test <3번의 태스크 폴더>
```

- [ ] `2 of 2 episodes written` 과 `ready for pi05 and gr00t_n17` 이 나온다. 에피소드가 빠졌으면 `datasets/local/setup_test.conversion_report.json` 의 `skipped` 를 본다.

---

## 5. 연결 시험 (가짜 모델)

모델 자리에 "지금 자세를 그대로 유지"만 답하는 가짜 서버를 둔다. checkpoint 가 없어도 카메라, 손, 팔, 실행기가 끝까지 이어지는지 볼 수 있다.

### 5-1. 실행기 설정

```bash
cd ~/SHAPE_UP_Tactile/policy_runner && uv sync --extra rig --extra dev && uv pip install -e ../third_party/paxini
```

```bash
cp -n config/runner.example.yaml config/runner.yaml; cp -n config/manifest.example.yaml config/manifest.yaml
```

- [ ] `config/runner.yaml` 을 고쳤다. 전에 쓰던 파일이 있으면 `cam_ext: 200` 과 `tactile_a: 100` 도 추가한다.

| 키 | 값 |
|---|---|
| `rig` | `../../recorder/config/rig.yaml` |
| `manifest` | `manifest.yaml` |
| `observation.max_age_ms` | `cam_wrist`, `cam_ext`, `arm_state`, `hand`, `tactile_a` 다섯 개 모두 |
| `execution.mode` | `dry_run` |

```bash
source .venv/bin/activate && policy-runner check config/runner.yaml
```

- [ ] 오류 없이 `streams arm_state, hand, cam_wrist, cam_ext` 가 나온다.

### 5-2. 실제 센서로 실행

녹화기를 끈다(카메라를 같이 쓸 수 없다). Hub 의 "모델 실행" 실행표 순서대로 켠다.

> **`arm_inference_pose3` 는 누르는 즉시 팔이 움직인다.** 작업 공간을 비운다.

- [ ] 모델 서버는 "가짜 모델 서버 (hold)" 를 켠다.
- [ ] 모델 실행기를 켜고 "모델 실행" 페이지에서 시작을 누른다.
- [ ] 상태가 `RUNNING` 이고 보낸 행 수가 계속 늘어난다. 실행기가 dry-run 이므로 손과 팔은 움직이지 않는다.
- [ ] 화면에 두 카메라 영상과 팔 관절값이 나온다. 손은 주먹 자세 값으로 고정돼 보인다 (`leap_policy` 가 dry-run 이라 실측이 아니라 명령값이다).
- [ ] 1분 돌린 뒤 정지하고 기록을 검사했다.

```bash
python audit/audit_trace.py "$(ls -t traces/2*.jsonl | head -1)"
```

- [ ] `0 problems` 다.

```bash
python audit/summary.py "$(ls -t traces/2*.jsonl | head -1)"
```

- [ ] 늦은 행(`late`) 비율을 적었다. 실제 PC 에서는 처음 재는 값이다.

### 5-2b. 촉각까지 보내기 (FTP-1 규격)

가짜 모델에 FTP-1 의 규격을 씌워서, 촉각 8곳이 끝까지 전달되는지 본다. Hub 의 가짜 서버와 실행기를 끄고 새 터미널에서 켠다.

```bash
cd ~/SHAPE_UP_Policy && uv run --project common policy-server hold deployments/ftp1.yaml
```

- [ ] Hub 에서 "촉각 영점" 을 한 뒤, 모델 실행기를 "FTP-1 로 실행" 을 켜고 시작한다.
- [ ] `RUNNING` 이고 스트림 목록에 `tactile_a` 가 나온다. `taxels, manifest` 오류가 나오면 센서 모델이 11/17 과 다른 것이니 적어 온다.

### 5-3. 실제 손 실측값으로 한 번 더

모델이 실제 손 자세를 보게 하려면 `leap_policy` 의 dry-run 을 꺼야 한다. 7번도 이 상태로 한다.

> dry-run 을 끄고 켜면 **LEAP 이 바로 주먹을 쥐고 그 자세를 유지한다.** LEAP 5V 를 편 손으로 켜고, 차단 수단을 손 닿는 곳에 두고, 손가락 주변을 비운다.

- [ ] 실행기와 `leap_policy` 를 끄고, `leap_policy` 를 dry-run 없이 켠 뒤 실행기를 다시 켰다. `runner.yaml` 은 계속 `mode: dry_run` 이다.
- [ ] `RUNNING` 이 되고, 손 관절값이 실제 손(주먹)과 맞다. 실행기를 시작해도 손은 주먹 그대로다.

---

## 6. GR00T 메모리 확인 (여유 있으면)

GR00T 는 가중치만 약 6.3 GB 이고 공식 최소 사양이 16 GB 다. 우리 checkpoint 가 나오기 전에 기본 모델과 예제 데이터로 5080 에서 도는지 먼저 본다.

```bash
cd ~/SHAPE_UP_Policy && git -C third_party/Isaac-GR00T lfs pull --include "demo_data/droid_sample/**"
```

다른 터미널에서 메모리를 1초마다 본다.

```bash
nvidia-smi --query-gpu=memory.used,memory.total --format=csv -l 1
```

```bash
scripts/run.sh gr00t_n17 third_party/Isaac-GR00T/scripts/deployment/standalone_inference_script.py --model-path nvidia/GR00T-N1.7-3B --dataset-path third_party/Isaac-GR00T/demo_data/droid_sample --embodiment-tag OXE_DROID_RELATIVE_EEF_RELATIVE_JOINT --traj-ids 1 --inference-mode pytorch --execution-horizon 8
```

- [ ] `out of memory` 없이 끝났다. 최대 메모리와 추론 시간을 적었다.
- [ ] 메모리가 부족하면 다른 GPU 프로그램을 끄고 한 번 더 해 본다. 그래도 안 되면 GR00T 는 GPU 서버에서 실행하고 ssh 터널로 연결한다.

π0.5 추론은 최대 6.4 GiB 를 썼다는 측정이 있다(RTX PRO 6000 에서 14 GB 로 제한). 5080 에서는 7번에서 확인한다.

---

## 7. 실제 checkpoint 실행 (학습이 끝난 뒤)

- [ ] checkpoint 폴더를 `~/SHAPE_UP_Policy/checkpoints/` 아래로 복사했다. π0.5 는 `params/` 와 `assets/` 만 있으면 된다.
- [ ] `~/SHAPE_UP_Policy/deployments/pi05.yaml` (또는 `gr00t_n17.yaml`)의 `checkpoint_dir` 과 `CHANGE_ME` 두 곳을 채웠다.
- [ ] 로봇 쪽 manifest 를 새로 만들었다.

π0.5:

```bash
cd ~/SHAPE_UP_Policy && third_party/openpi/.venv/bin/policy-server manifest deployments/pi05.yaml > ~/SHAPE_UP_Tactile/policy_runner/config/manifest.yaml
```

GR00T:

```bash
cd ~/SHAPE_UP_Policy && third_party/Isaac-GR00T/.venv/bin/policy-server manifest deployments/gr00t_n17.yaml > ~/SHAPE_UP_Tactile/policy_runner/config/manifest.gr00t_n17.yaml
```

FTP-1:

```bash
cd ~/SHAPE_UP_Policy && third_party/ftp1-policy/.venv/bin/policy-server manifest deployments/ftp1.yaml > ~/SHAPE_UP_Tactile/policy_runner/config/manifest.ftp1.yaml
```

- [ ] FTP-1 이면 서버를 켜기 전에 "촉각 영점" 을 했다. 손에 아무것도 닿지 않은 상태에서 한다.
- [ ] D435i 화면이 2번에서 저장한 화면과 같다.
- [ ] Hub 에서 5-3 과 같은 방식(`leap_policy` dry-run 끔, `mode: dry_run`)으로 켠다. 가짜 서버 대신 그 모델의 서버를 켜고 "준비됨"을 기다린다. GR00T 나 FTP-1 이면 모델 실행기의 "… 로 실행" 옵션도 켠다.
- [ ] dry-run 으로 돌려 왕복 시간, `HOLD` 비율, 최대 GPU 메모리를 적었다.
- [ ] 관절 그래프에서 모델 예측이 지금 자세 근처에서 시작하고 갑자기 튀지 않는다. 물체를 옮기면 예측이 달라진다.

여기까지 확인한 뒤 `mode: hand` 와 팔 명령을 어떻게 진행할지 정한다.

---

## 문제가 났을 때

| 증상 | 확인할 것 |
|---|---|
| `serial ... not connected` | 시리얼이 틀렸거나 카메라가 Robot PC 에 꽂혀 있다 |
| 카메라 `open failed` | ROS 카메라 노드, 녹화기, 실행기 중 다른 하나가 카메라를 쓰고 있다 |
| 실행기가 `hand: nothing usable` 로 멈춤 | `leap_policy` 가 꺼져 있거나 PR #4 전 코드다 |
| `manifest differs from the server` | 메시지에 나온 항목을 맞춘다. manifest 는 손으로 고치지 않고 7번 명령으로 다시 만든다 |
| `fill in manifest`, `no checkpoint at` | `deployments/*.yaml` 을 아직 채우지 않았다 (7번) |
| `no environment for ...` | 4번의 `scripts/setup.sh` 가 끝나지 않았다 |
| `GatedRepoError`, `401` | GR00T 승인이나 `hf auth login` 이 안 됐다 (0, 4번) |
| `Address already in use` (8000) | 다른 모델 서버, 가짜 서버, ssh 터널 중 하나가 켜져 있다 |

## 적어 올 값

| 번호 | 항목 | 값 |
|---|---|---|
| 2 | D405 시리얼 / USB 버전 | |
| 2 | D435i 시리얼 / USB 버전 | |
| 2 | D435i 높이, 로봇 base 까지 거리, 사진 위치 | |
| 3 | `cam_wrist.rotation_deg` | |
| 3 | 카메라 Hz (손목 / 외부) | |
| 4 | GPU 메모리 전체 / 평소 사용량 | |
| 4 | π0.5, GR00T, FTP-1 설치 결과 | |
| 5 | `late` 비율, 감사 결과 | |
| 6 | GR00T 최대 메모리, 추론 시간 | |
| 7 | 왕복 시간, `HOLD` 비율, 최대 메모리 (모델별) | |
