# π0.5 Full Fine-Tuning 실행 가이드 (GPU 서버 에이전트용)

> **작성일**: 2026-12-28
> **대상 환경**: GPU 학습 서버 (RTX PRO 6000 Blackwell 96 GB 등 VRAM ≥ 80 GB)
> **목표**: 2026-12-28에 수집한 OMY-F3M(6축) + LEAP Hand(16축) `pick_cup` 30개 에피소드를 내려받아 LeRobot v2.1 데이터셋으로 변환하고, `SHAPE_UP_Policy` 기준으로 **π0.5 백본 포함 Full Fine-Tuning**을 수행한 뒤, 내일 현장 RTX 5080 PC에서 서빙할 체크포인트(`params/` + `assets/`)를 준비한다.

---

## 에이전트 실행 원칙 (반드시 준수)

1. **추측 금지, 단계별 게이트 검증**: 각 단계(Gate 0 ~ Gate 5)의 완료 조건을 명령 출력으로 직접 확인한 뒤 다음 단계로 넘어간다.
2. **장시간 작업은 반드시 `tmux`에서 실행 + 로그 저장**: 데이터 변환·학습이 SSH 단절로 죽지 않게 `tmux` 세션 안에서 실행하고 `tee`로 로그를 남긴다.
3. **사전 점검 실패 시 즉시 중단 후 사용자 보고**: VRAM이 70 GB 미만이거나 디스크 여유가 100 GB 미만이거나, `SHAPE_UP_Policy` 클론 권한/네트워크가 막히면 임의로 우회하지 말고 사용자에게 보고한다.
4. **내일 서빙과의 규격 일치 엄수**:
   - 서빙 레포는 `sehwa118/SHAPE_UP_Policy` (`models/pi05/serve.py`)다.
   - 반드시 **`SHAPE_UP_Policy`의 `models/pi05/finetune.py` (`pi05_omy_leap`)** 로 학습한다 (`openpi-RLT` 구버전 config 사용 금지).
   - 카메라 2대(`cam_wrist` 240×240, `cam_ext` 480×640), `mount: stock`, `hand_action: sent`, 22축 `DeltaActions` 학습 → `AbsoluteActions` 출력 규격을 절대 바꾸지 않는다.

---

## 전달 데이터셋 정보 (User PC에서 HTTP 서빙 중)

당시 현장 User PC(RTX 5080)의 임시 HTTP 서버에서 전달했다.

- **다운로드 URL**은 데이터 담당자에게 확인한다.
- **파일**:
  - `pick_cup_20261228_30eps.tar` (1.4 GB)
  - `SHA256SUMS` (`d7fb9252c2d299a01348170eaf284d9e4978ec19b6a80a1f0dbdc792da94345e`)
- **tar 내부 구성**:
  - `2026-12-28_1801_hamin/` — 14개 에피소드 (전부 `success`, `pose_4`, `mount: stock`)
  - `2026-12-28_1821_jiwoo/` — 16개 에피소드 (전부 `success`, `pose_4`, `mount: stock`)
  - `rig.yaml` — 녹화 시 사용한 설정 (`cam_wrist` `rotation_deg: 90`, `crop: {x: 0, y: 184, width: 240, height: 240}`, `cameras: [cam_wrist, cam_ext]`, `mount: stock`)
- **총 규모**: 30 에피소드, 약 16,025 프레임 (30 fps, 약 8.9분)
- **에피소드 프롬프트 (`episode.json`의 `text`)**:
  `"Pick up the cup and place on the brown box"` (30개 모두 동일)

---

## Gate 0. 서버 환경 점검

작업 전 아래 항목을 한 번에 확인한다.

```bash
nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total --format=csv
df -h ~
for cmd in git git-lfs uv ffmpeg tmux curl sha256sum; do
  command -v "$cmd" && "$cmd" --version 2>&1 | head -n 1 || echo "MISSING: $cmd"
done
gh auth status 2>&1 || true
```

**통과 기준**:
- GPU VRAM 여유 **≥ 80 GB** (π0.5 full fine-tuning은 공식 기준 > 70 GB 필요). 만약 70 GB 미만이면 사용자에게 보고하고 LoRA 또는 batch size 축소 여부를 확인한다.
- 디스크 여유 **≥ 100 GB** (venv + `pi05_base` 가중치 + 데이터셋 + 체크포인트 여러 개).
- `uv`, `git-lfs`, `ffmpeg`, `tmux` 설치됨.
  - **`ffmpeg`는 필수** (`scripts/convert_dataset.sh`가 `--image-mode video`로 mp4 인코딩할 때 필요). 없으면 `sudo apt update && sudo apt install -y ffmpeg git-lfs tmux` 등으로 설치하거나 사용자에게 요청.

---

## Gate 1. 데이터 다운로드 및 무결성 검증

```bash
mkdir -p ~/data/pick_cup_20261228_30eps
cd ~/data/pick_cup_20261228_30eps

BASE_URL="${DATASET_BASE_URL:?데이터 담당자에게 받은 다운로드 URL을 설정하세요}"
curl -fL -O "$BASE_URL/SHA256SUMS"
curl -fL -C - -O "$BASE_URL/pick_cup_20261228_30eps.tar"

sha256sum -c SHA256SUMS
tar -xf pick_cup_20261228_30eps.tar
ls -la
```

**통과 기준**:
- `pick_cup_20261228_30eps.tar: OK` 출력.
- 압축 해제 후 `2026-12-28_1801_hamin/`, `2026-12-28_1821_jiwoo/`, `rig.yaml` 3개가 존재.
- 에피소드 개수 확인: `find ~/data/pick_cup_20261228_30eps -name episode.json | wc -l` → **`30`**.

---

## Gate 2. 레포 준비 + 필수 버그 패치 + `pi05` 환경 설치

두 레포(`SHAPE_UP_Policy`, `SHAPE_UP_Tactile`)를 같은 부모 폴더(예: `~/`)에 나란히 둔다. (이미 클론돼 있으면 최신으로 업데이트한다.)

```bash
cd ~
# 1) SHAPE_UP_Policy (private: 접근 권한 있는 GitHub 계정 필요)
if [ ! -d ~/SHAPE_UP_Policy ]; then
  git clone https://github.com/sehwa118/SHAPE_UP_Policy.git ~/SHAPE_UP_Policy
else
  git -C ~/SHAPE_UP_Policy pull --ff-only
fi

# 2) SHAPE_UP_Tactile (데이터 변환기 tactile_rec 제공)
if [ ! -d ~/SHAPE_UP_Tactile ]; then
  git clone https://github.com/chlgkals07/SHAPE_UP_Tactile.git ~/SHAPE_UP_Tactile
else
  git -C ~/SHAPE_UP_Tactile fetch origin
fi
```

### ⚠️ 필수 패치 확인 (`--image-mode video` 2번째 에피소드 실패 버그)

2026-12-28 현재 `chlgkals07/SHAPE_UP_Tactile`의 `origin/main`에는 PR #4의 `cef3fab` 수정이 아직 머지되지 않았을 수 있다. 이 수정이 없으면 `scripts/convert_dataset.sh`(`--image-mode video`)가 **2번째 에피소드에서 반드시 실패**한다 (`lerobot`이 전달받은 `features` dict를 제자리에서 수정하기 때문).

반드시 확인한다:
```bash
grep -n "deepcopy(wanted)" ~/SHAPE_UP_Tactile/recorder/src/tactile_rec/convert/dataset.py
```

- 출력이 **있으면**: 패치 불필요.
- 출력이 **없으면**: `~/SHAPE_UP_Tactile/recorder/src/tactile_rec/convert/dataset.py`에 아래 2곳을 적용한다:
  1. 파일 상단 import에 `import copy` 추가
  2. `LeRobotV21Writer.add()` 내부의
     ```python
     self.dataset = self._cls.create(features=wanted, **self._args, **extra)
     ```
     를 아래로 변경:
     ```python
     self.dataset = self._cls.create(
         features=copy.deepcopy(wanted), **self._args, **extra
     )
     ```

### `pi05` 환경 설치 및 GPU 확인

```bash
cd ~/SHAPE_UP_Policy
scripts/setup.sh pi05
scripts/run.sh pi05 -c "import jax; print('JAX devices:', jax.devices())"
```

**통과 기준**:
- `[setup] pi05 ready: .../third_party/openpi/.venv` 출력.
- `JAX devices: [CudaDevice(id=0)]` (반드시 `CudaDevice`여야 함. `CpuDevice`면 CUDA/드라이버 문제이므로 중단).

---

## Gate 3. LeRobot v2.1 데이터셋 변환 및 검증

**중요**: 반드시 tar 안에 들어 있던 `rig.yaml`을 `RIG_CONFIG`로 넘긴다. 그래야 `cam_wrist` 크롭(`240×240`)과 `mount: stock`이 오늘 녹화본과 정확히 일치한다.

```bash
cd ~/SHAPE_UP_Policy
SHAPE_UP_TACTILE=~/SHAPE_UP_Tactile \
RIG_CONFIG=~/data/pick_cup_20261228_30eps/rig.yaml \
scripts/convert_dataset.sh pick_cup_20261228 ~/data/pick_cup_20261228_30eps
```

### 변환 결과 검증 (모두 통과해야 학습 시작)

```bash
python3 - <<'PY'
import json, pathlib

ds = pathlib.Path.home() / "SHAPE_UP_Policy/datasets/local/pick_cup_20261228"
info = json.loads((ds / "meta/info.json").read_text())
report = json.loads((ds.parent / "pick_cup_20261228.conversion_report.json").read_text())
tasks = [json.loads(line) for line in (ds / "meta/tasks.jsonl").read_text().splitlines() if line.strip()]

print("episodes:", info["total_episodes"], "frames:", info["total_frames"], "fps:", info["fps"])
print("skipped:", len(report.get("skipped", [])))
print("tasks:", tasks)
for k in ("observation.state", "action", "observation.images.cam_wrist", "observation.images.cam_ext"):
    f = info["features"][k]
    print(f"  {k}: dtype={f['dtype']} shape={f['shape']}")

assert info["total_episodes"] == 30, f"expected 30 episodes, got {info['total_episodes']}"
assert len(report.get("skipped", [])) == 0, f"skipped episodes: {report['skipped']}"
assert info["fps"] == 30
assert tuple(info["features"]["observation.state"]["shape"]) == (22,)
assert tuple(info["features"]["action"]["shape"]) == (22,)
assert tuple(info["features"]["observation.images.cam_wrist"]["shape"]) == (240, 240, 3)
assert tuple(info["features"]["observation.images.cam_ext"]["shape"]) == (480, 640, 3)
assert info["features"]["observation.images.cam_wrist"]["dtype"] == "video"
assert info["features"]["observation.images.cam_ext"]["dtype"] == "video"
assert (ds / "meta/modality.json").is_file()
print("ALL DATASET CHECKS PASSED")
PY
```

**통과 기준**:
- `ALL DATASET CHECKS PASSED` 출력.
- `tasks`에 `"Pick up the cup and place on the brown box"`가 들어 있음.

---

## Gate 4. 정규화 통계 (`norm_stats.json`) 계산

```bash
cd ~/SHAPE_UP_Policy
OMY_LEAP_DATASET=local/pick_cup_20261228 \
scripts/run.sh pi05 models/pi05/norm_stats.py
```

**검증**:
```bash
python3 - <<'PY'
import json, math, pathlib

p = pathlib.Path.home() / "SHAPE_UP_Policy/assets/pi05_omy_leap/local/pick_cup_20261228/norm_stats.json"
assert p.is_file(), f"missing {p}"
data = json.loads(p.read_text())["norm_stats"]
for k in ("state", "actions"):
    vals = data[k]["mean"] + data[k]["std"] + data[k]["q01"] + data[k]["q99"]
    assert len(data[k]["mean"]) == 22, f"{k} len != 22"
    assert all(math.isfinite(x) for x in vals), f"non-finite in {k}"
    print(f"{k}: dim={len(data[k]['mean'])} std_min={min(data[k]['std']):.4f} std_max={max(data[k]['std']):.4f}")
print("NORM STATS OK:", p)
PY
```

---

## Gate 5. π0.5 Full Fine-Tuning 실행 (백본 포함)

### 학습 설정 확인

`models/pi05/omy_leap_config.py` 기본 구성:
- 모델: `Pi0Config(pi05=True, action_horizon=50)` (`discrete_state_input=True` 자동 활성화, `bfloat16`, PaliGemma 2B 백본 + 300M action expert 전체 파인튜닝)
- 카메라: `("cam_wrist", "cam_ext")` → `cam_ext`=`base_0_rgb`, `cam_wrist`=`left_wrist_0_rgb`, `right_wrist_0_rgb`=masked blank
- 액션: 22축 `DeltaActions` 학습 → 추론 시 `AbsoluteActions`로 복원
- 사전학습 가중치: `gs://openpi-assets/checkpoints/pi05_base/params` (최초 실행 시 자동 다운로드, 약 10 GB; 이미 캐시가 있으면 `OPENPI_DATA_HOME` 환경변수로 지정 가능)
- 메모리 설정: `finetune.py`가 `XLA_PYTHON_CLIENT_MEM_FRACTION=0.9` 기본 지정

### 권장 하이퍼파라미터 (30 에피소드 / 16,025 프레임, RTX PRO 6000 96 GB)

- `--batch-size=32` (기본값; 약 500 step = 1 epoch)
- `--num-train-steps=15000` (약 30 epoch — 30 에피소드 기준 과적합을 피하면서 충분히 수렴하는 구간. 사용자가 30,000 step을 원하면 `30000`으로 실행)
- `--save-interval=1000` (1,000 step마다 체크포인트 저장)
- `--keep-period=3000` (`3000, 6000, 9000, 12000, 15000` 영구 보존 — 내일 실기 테스트 시 과적합 전/후 체크포인트 비교 가능)
- `wandb` 로그인이 되어 있지 않다면 반드시 `--no-wandb-enabled` 추가 (로그인 프롬프트로 멈추는 것 방지)

### `tmux`로 학습 시작

```bash
mkdir -p ~/SHAPE_UP_Policy/logs
tmux new-session -d -s pi05_train 'bash -lc "
  cd ~/SHAPE_UP_Policy && \
  OMY_LEAP_DATASET=local/pick_cup_20261228 \
  scripts/run.sh pi05 models/pi05/finetune.py \
    --exp-name=pick_cup_20261228 \
    --batch-size=32 \
    --num-train-steps=15000 \
    --save-interval=1000 \
    --keep-period=3000 \
    --overwrite \
    --no-wandb-enabled \
    2>&1 | tee logs/train_pick_cup_20261228.log
"'
```

*(※ 이미 같은 이름의 체크포인트가 있고 이어서 학습하려면 `--overwrite` 대신 `--resume` 사용. `OPENPI_DATA_HOME`에 기존 `pi05_base` 캐시가 있으면 앞에 `OPENPI_DATA_HOME=<캐시경로>`를 붙인다.)*

### 초기 정상 동작 확인 (학습 시작 후 5~10분 뒤 반드시 점검)

1. `tmux capture-pane -pt pi05_train -S -40` 또는 `tail -n 40 ~/SHAPE_UP_Policy/logs/train_pick_cup_20261228.log` 확인:
   - `pi05_base` 다운로드 및 XLA 컴파일(수 분 소요) 이후 step 로그가 정상 출력되는지 확인.
   - `loss`가 유한값이며 점진적으로 내려가는지 확인 (NaN/inf 없어야 함).
   - `step/s`와 예상 완료 시각을 기록한다.
2. `nvidia-smi`로 GPU 사용률(90%+)과 VRAM 사용량을 확인한다.
   - 만약 컴파일/첫 스텝에서 OOM이 나면: 다른 GPU 점유 프로세스를 먼저 확인하고, 그래도 부족하면 `--batch-size=16`으로 재시도한다.
3. 디스크 여유 모니터링: 체크포인트 1개(학습 상태 포함)가 수 GB~수십 GB일 수 있으므로 `df -h ~`를 주기적으로 확인한다.

---

## Gate 6. 학습 완료 후 추론용 체크포인트 검증 및 패키징

학습이 끝나면 `~/SHAPE_UP_Policy/checkpoints/pi05_omy_leap/pick_cup_20261228/` 아래에 보존된 step 디렉터리들(`3000`, `6000`, `9000`, `12000`, `14999` 등)이 생성된다.

### 1) 체크포인트 구조 확인

추론 PC(RTX 5080)로 옮길 때는 **각 step 폴더 안의 `params/`와 `assets/`만 필요**하다 (`train_state/` 등 optimizer 상태는 매우 크고 추론에 불필요하므로 제외한다).

```bash
CKPT_ROOT=~/SHAPE_UP_Policy/checkpoints/pi05_omy_leap/pick_cup_20261228
ls -la "$CKPT_ROOT"
# 최종 step 폴더 확인 (예: 14999)
STEP=$(ls -1 "$CKPT_ROOT" | grep -E '^[0-9]+$' | sort -n | tail -1)
echo "Latest step: $STEP"
ls -la "$CKPT_ROOT/$STEP"
find "$CKPT_ROOT/$STEP/assets" -name "norm_stats.json"
```

**주의 (`serve.py` 요구사항)**:
- `<STEP>/assets/` 아래에 `norm_stats.json`이 **정확히 1개** 존재해야 한다 (`models/pi05/serve.py`의 `find_norm_stats`가 1개가 아니면 에러 발생).
- 만약 `<STEP>/assets/`가 비어 있다면 `~/SHAPE_UP_Policy/assets/pi05_omy_leap/local/pick_cup_20261228/norm_stats.json`을 `<STEP>/assets/local/pick_cup_20261228/norm_stats.json`으로 복사한다.

### 2) GPU 서버에서 서빙 스모크 테스트 (선택이지만 강력 권장)

실제 5080 PC로 옮기기 전에 GPU 서버에서 로드와 1회 추론이 통과하는지 확인한다:

```bash
cd ~/SHAPE_UP_Policy
scripts/run.sh pi05 - <<PY
import numpy as np, sys
sys.path.insert(0, "models/pi05")
import omy_leap_config, serve

ckpt = "checkpoints/pi05_omy_leap/pick_cup_20261228/${STEP}"
pol = serve.load_policy(omy_leap_config.make_config(), ckpt)
req = {
    "state": np.zeros(22, dtype=np.float32),
    "images": {
        "cam_wrist": np.zeros((240, 240, 3), dtype=np.uint8),
        "cam_ext": np.zeros((480, 640, 3), dtype=np.uint8),
    },
    "prompt": "Pick up the cup and place on the brown box",
}
act = pol.infer(req)
print("actions shape:", act.shape, "dtype:", act.dtype, "finite:", np.isfinite(act).all())
print("first row[:6] (arm):", np.round(act[0, :6], 4))
assert act.shape == (50, 22) and np.isfinite(act).all()
print("INFERENCE SMOKE TEST PASSED")
PY
```

### 3) RTX 5080 PC 전송용 패키징 (`params/` + `assets/`만)

최종 step(및 비교용 중간 step 1개, 예: `9000`과 최종 `14999`)에서 `params/`와 `assets/`만 묶는다:

```bash
mkdir -p ~/export_ckpt
cd ~/SHAPE_UP_Policy/checkpoints/pi05_omy_leap/pick_cup_20261228
tar -cf ~/export_ckpt/pi05_pick_cup_20261228_${STEP}.tar "${STEP}/params" "${STEP}/assets"
cd ~/export_ckpt
sha256sum "pi05_pick_cup_20261228_${STEP}.tar" > SHA256SUMS
ls -lh ~/export_ckpt
```

---

## 내일 현장 RTX 5080 PC 연동 요약 (참고용)

현장 5080 PC에는 `~/SHAPE_UP_Policy` (`scripts/setup.sh pi05`)와 `~/SHAPE_UP_Tactile` (`policy_runner`, `ArmOmyCommand`, Control Hub)가 이미 세팅되어 있다. 내일 아래 4단계만 하면 바로 `dry_run` 검증에 들어갈 수 있다:

1. 체크포인트 배치: `~/SHAPE_UP_Policy/checkpoints/pi05_omy_leap/pick_cup_20261228/<STEP>/{params,assets}`
2. `~/SHAPE_UP_Policy/deployments/pi05.yaml` 수정:
   ```yaml
   checkpoint_dir: checkpoints/pi05_omy_leap/pick_cup_20261228/<STEP>
   manifest:
     checkpoint: pi05_pick_cup_20261228_<STEP>
     norm_stats_id: pick_cup_20261228
   ```
3. 로봇 쪽 manifest 재생성:
   ```bash
   cd ~/SHAPE_UP_Policy && \
   third_party/openpi/.venv/bin/policy-server manifest deployments/pi05.yaml \
     > ~/SHAPE_UP_Tactile/policy_runner/config/manifest.yaml
   ```
4. Control Hub에서 `policy_server` 켜고 `ready` 확인 → **`mode: dry_run`** 으로 먼저 `policy` 실행 확인 후, 안전 점검 거쳐 `hand` → `arm` → `live` 순으로 진행.

---

## 작업 완료 시 사용자에게 보고할 항목

에이전트는 모든 단계가 끝나면 아래 표를 채워 사용자에게 보고한다.

| 항목 | 결과 |
|---|---|
| GPU / VRAM / 드라이버 | |
| 데이터 다운로드 & SHA256 검증 | |
| `dataset.py` `deepcopy` 패치 여부 | |
| 변환 결과 (`total_episodes`, `total_frames`, `skipped`) | |
| `norm_stats.json` 경로 및 검증 | |
| 학습 설정 (`batch_size`, `num_train_steps`, `keep_period`) | |
| 학습 속도(`step/s`), 총 소요 시간, 초기→최종 loss | |
| 보존된 체크포인트 step 목록 및 추론 스모크 테스트 결과 | |
| 내일 5080 PC로 가져갈 tar 파일 경로 및 SHA256 | |
