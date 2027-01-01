# Fold Glasses 공통 π0.5 재평가

[기존 실행의 재현성 점검](2027-01-01-reproducibility.md) · [평가 코드](reevaluate.py) · [실행기](run.sh) · [검사](test_reevaluate.py)

## 비교 규칙

- 네 조건의 학습 시드는 0, 장면 시드는 2000~2049, trial은 0이다. 12스텝마다 `scene_seed * 10000 + decision_idx`로 π0.5 추론 키를 지정한다.
- 프로세스당 `FrozenPi05VLA`를 한 번만 생성한다. 모든 워커는 하나의 GPU 실행 스레드를 통해 같은 가중치와 추론 함수를 쓴다. actor는 같은 구조의 JIT 함수에 각 체크포인트의 가중치를 넘긴다.
- 기본값은 워커 4개다. 장면을 번호순으로 고정 분할하고 한 장면을 담당하는 워커가 매번 그 시드로 리셋한다. 순서는 BASE → IID → Global → Proprio → Tactile → BASE 반복이다. 각 조건에서 Last, Best를 순서대로 평가한다. 기본 실행은 50장면 × 10회로 총 500에피소드다.
- BASE에서는 actor를 완전히 건너뛴다. 평가 시 PaXini 패드는 장착하고 탐색 노이즈와 촉각 피처는 끈다. 학습 때의 촉각은 탐색 분포에만 쓰였고 actor의 상태 입력은 모두 23차원이다. 행동이 달라진 뒤에는 각 정책의 실제 관측을 다시 추론한다.
- 각 정책의 첫 관측, 모델 변환 입력, 로봇 상태, 특징 z, π0.5 제안 행동이 공통 BASE와 같은지 확인한다. 정책별로 달라져야 하는 실행 행동은 이 검사에서 제외한다. 마지막 BASE 반복에서는 모든 청크의 관측, 추론 결과, 실제 실행 명령, 종료 스텝과 성공 여부까지 대조한다. 이 검사는 관측 경계의 일치를 검사하며 전체 MuJoCo 내부 상태를 저장하지 않는다.
- 불일치가 있으면 해당 시드와 처음 달라진 필드를 저장하고 평가를 중단한다. 중간 결과로 성공률을 집계하지 않는다. 재시작 시 새 디렉터리를 사용한다. 다른 프로세스의 부분 결과는 합치지 않는다.

## 2027-01-01 자동 재평가 예약

05시 40분(KST)에 GPU 서버의 별도 tmux 세션 `fold_paired_s0`에서 [queue.sh](queue.sh)를 시작했다. 대상은 `fold_synergy_s0_20261231_142205` 한 건이다. 노트북을 꺼도 서버에서 대기한다. 서버가 재부팅되면 자동 복구되지 않는다.

- 30초마다 학습 종료를 확인한다. 네 조건의 `DONE`과 전체 `EXIT 0`을 확인한 후 평가 코드와 학습 소스의 해시, 설정, Last·Best 체크포인트 8개를 검사한다. 학습 실패나 검사 오류가 발생하면 이유를 기록하고 종료한다.
- GPU 0의 여유 VRAM이 38GiB, 사용 가능한 RAM 추정치가 32GiB 이상일 때 워커 4개로 500에피소드를 한 번 실행한다. 메모리가 부족하면 60초마다 다시 확인한다. RAM 추정에는 서버의 메모리 한도와 회수 가능한 파일 캐시를 반영한다.
- 상태는 `WAIT_TRAINING` → `CHECKING` → 필요시 `WAIT_RESOURCES` → `RUNNING` → `DONE` 순서로 바뀐다. 오류 시 `FAILED`와 종료 코드를 남긴다. 대기 프로세스는 `queue.pid`, 평가 프로세스는 `evaluation.pid`에 기록한다. 예약이 살아 있는 동안 수동 평가를 추가로 시작하지 않는다.
- 정상 완료 시 `/workspace/users/jiwoo/dexjoco_rlt_runs/fold_glasses_paired_s0_20261231_142205/`에 `results.md`와 `summary.json`이 생성된다.

```bash
ssh gpu
cd /workspace/users/jiwoo/fold_glasses_paired_eval/after_fold_synergy_s0_20261231_142205
tmux ls
cat status
tail -n 30 queue.log
```

## 서버 수동 실행

서버 개인 디렉터리는 `/workspace/users/jiwoo/fold_glasses_paired_eval/`이다. 학습 로그 사본의 `code/` 디렉터리에서 라이브러리를 불러오고 원본 학습 파일과 결과는 수정하지 않는다.

1. [공용 서버 실행 규칙](../../../GEMINI.md)에 따라 계정과 사용 현황을 확인한다. GPU를 사용하지 않는 사전 검사는 다음과 같다.

```bash
ssh gpu
whoami
cat /workspace/README.md
nvidia-smi
tmux ls
/workspace/miniforge3/bin/nvitop -1
ls /workspace/users/jiwoo/dexjoco_rlt_runs
cd /workspace/users/jiwoo/fold_glasses_paired_eval
bash run.sh
```

`bash run.sh`는 CPU에서 파일을 확인한다. 학습 진행 중에는 완료된 조건만 확인한 뒤 대기 중인 모드를 출력하고 1로 종료한다. 완료 조건은 네 개의 `summary.json`과 프레임 예산, 학습 설정의 일치, actor 역직렬화, 파라미터 키·차원·dtype·유한성 검사를 통과해야 한다. 실행 전에는 학습 시퀀스 종료 코드 0도 확인한다.

2. 온전한 50회 평가 하나는 기존 로그에서 약 749~785초였다. 10개 묶음에 단순 적용하면 약 2시간 5분~2시간 11분이다. 실제로는 초기 컴파일, 고정 워커별 부하 편차와 서버 부하를 고려해 약 2~3시간을 예상한다. 메모리는 기존 학습의 자원 계획인 VRAM 22~38GiB와 RAM 16~32GiB를 보수적인 참고치로 삼는다. 새 평가기의 실측치는 아직 없다. 공용 서버 일정 공유 후 전체 평가를 한 세션에서 실행한다.

```bash
cd /workspace/users/jiwoo/fold_glasses_paired_eval
stamp=$(TZ=Asia/Seoul date +%Y%m%d_%H%M%S)
tmux new-session -d -s "fold_paired_$stamp" -c "$PWD" \
  "exec bash run.sh --run > paired_$stamp.log 2>&1"
tail -f "paired_$stamp.log"
```

기본 실행은 세부 옵션 없이 네 조건의 Last와 Best를 모두 포함한다. 진단 실행이 필요할 때만 다음 옵션을 쓴다.

| 옵션 | 범위 |
|---|---|
| `--kind base --episodes 3 --workers 1` | 원본만 2000~2002에서 두 번씩 평가한다. 독립 프로세스 간 차이를 확인할 때 동일 명령으로 두 번 실행하고 각 출력의 같은 시드 BASE 기록을 비교한다. |
| `--kind last` 또는 `--kind best` | 선택한 체크포인트 종류만 네 조건에서 비교한다. |
| `--episodes N` | 2000부터 연속 N장면을 사용한다. 1~50 범위다. |
| `--workers N` | 워커를 1~4개로 지정한다. 워커 수가 달라진 결과는 진단용으로 구분한다. |

## 결과 판독

기본 결과 경로는 `/workspace/users/jiwoo/dexjoco_rlt_runs/fold_glasses_paired_<UTC시각>/`이다. 경로가 이미 존재하면 덮어쓰지 않는다.

- `manifest.json`은 가중치 파일별 SHA-256, 학습 스텝, 기준 설정, 정규화, 평가 코드와 원본 소스 목록의 해시를 담는다. π0.5는 체크포인트 경로를 기록한다.
- `<seed>_<policy>.json`은 청크별 SHA-256을 담는다. `base`와 `wrist`는 카메라 입력, `state`는 로봇 상태, `transformed`는 전처리 후 입력, `z`는 VLA 특징, `a_bar`는 π0.5 제안, `executed`는 적용 명령이다. `<seed>_mismatch.json`의 청크 번호는 0부터 시작한다.
- `summary.json`과 `results.md`는 모든 대조 검사를 통과했을 때 작성한다. 주 결과는 네 Last의 공통 BASE 대비 차이와 Tactile의 Proprio 대비 차이다. Best는 보조 결과로 제시한다. 마지막 BASE 반복은 추가 독립 표본으로 세지 않는다.
- 검증된 결과 문서를 이 디렉터리에 날짜별로 기록하고 [실험 목록](../README.md)을 갱신한다. 원시 체크포인트는 서버에 유지한다.

## 구현 검증

2027-01-01에 로컬 CPU 테스트 7개가 통과했다. 이 중 실제 MuJoCo 파이프 테스트는 대체 정책과 소형 actor로 장면 2000에서 13스텝을 실행해 마지막 부분 청크와 BASE 반복을 확인했다. 모의 실험은 단일 VLA 생성, 워커 고정, 8개 actor 적용, 입력 오류, 의도적인 첫 청크 및 후속 청크 불일치, 중단 시 집계 차단을 검사했다.

서버 CPU에서는 6개가 통과했고 별도의 로컬 MuJoCo 테스트는 건너뛰었다. 완료된 IID·Global의 실제 Last·Best 네 개를 기존 시연 캐시의 같은 입력으로 계산해 서로 다른 유한한 `(1, 12, 22)` 출력을 확인했다. 로컬 테스트는 실제 π0.5의 GPU 추론을 검증하지 않는다.

## Seed 1·2 반복 실험 준비 (2027-01-01)

[replicate.py](replicate.py)는 seed 0의 고정 소스와 조건별 저장 설정을 읽어 학습 시드와 출력 경로만 바꾼다. 각 시드에서 IID → Global → Proprio → Tactile 순으로 학습하고 같은 시드의 Last·Best를 [공통 평가기](reevaluate.py)로 비교한다. 학습 중 개별 실행의 내장 평가도 유지한다. 시드별로 별도 프로세스에서 π0.5를 한 번 로드하므로 BASE는 시드별로 기록한다.

- 학습 조건은 동기 수집기 1개, 탐색 rank 8, 워밍업 15,000회, 조건당 온라인 100,000프레임 이상, 프레임당 업데이트 1회다. 마지막 에피소드가 끝날 때까지 수집한다.
- 원래 학습기의 장면 생성 규칙에 따라 시드 1은 11000번, 시드 2는 12000번부터 시작한다. 같은 학습 시드 안에서 네 조건에 동일한 장면 순서를 사용한다. 검증 장면은 1000~1014, 테스트 장면은 2000~2049로 고정한다.
- 재평가는 시드당 500에피소드이며 워커는 4개다. 학습 시드가 다른 체크포인트를 섞으면 중단한다. 기존 출력이 있으면 시작하지 않는다. 실패한 실험은 자동으로 덮어쓰거나 재개하지 않는다.
- 서버 개인 경로는 `/workspace/users/jiwoo/fold_glasses_paired_eval/replicate_s1_s2_20270101/`이다. 아래 명령은 학습과 예약을 하지 않는 CPU 사전 검사다.

```bash
cd /workspace/users/jiwoo/fold_glasses_paired_eval/replicate_s1_s2_20270101
/workspace/users/jiwoo/openpi-RLT/.venv/bin/python -u replicate.py
```

사용자 승인과 공용 서버 일정 공유 후 서버 상태를 다시 점검한다. 실행할 때만 서버 tmux에서 위 명령에 `--train`을 추가한다. 특정 시드만 실행할 때는 `--seed 1` 또는 `--seed 2`를 추가한다. 각 작업 시작 전 GPU 여유 38GiB와 회수 가능한 캐시를 고려한 RAM 여유 32GiB를 확인하고 부족하면 60초 대기한다. 이 기준은 메모리 예약이나 사용량 제한 기능을 제공하지 않는다.

seed 0에서 네 조건 학습과 내장 평가는 22시간, 별도 재평가는 1시간 39분이 걸렸다. 두 시드의 순차 실행은 대기 제외 약 47시간 20분으로 추정한다. 서버 CPU 검사에서 8개 설정을 대조했고 테스트 10개가 통과했다. 별도 MuJoCo 통합 검사는 생략했다.

### 2027-01-01 21시 예약

공용 일정 공유와 사용자 승인을 확인한 뒤 18시 18분 KST에 서버 tmux 세션 `fold_s12_2100`에서 `replicate.py --train --start-kst 2027-01-01T21:00`을 실행했다. 등록 당시 상태는 `WAIT_TIME`이었고 중복 실행 잠금을 확인했다. 서버 재시작 시에는 대기가 복구되지 않는다.

21시에 서버 사용 현황과 메모리를 확인한다. GPU 0의 여유 VRAM 38GiB, 공유 메모리 한도와 회수 가능한 캐시를 반영한 추정 RAM 32GiB가 모두 확보될 때까지 60초마다 재확인한다. 각 학습 및 재평가 시작 직전에도 같은 조건을 확인한다. 다른 사용자의 종료 시각은 가정하지 않는다. 출력 충돌, 설정 불일치, 학습 또는 재평가 실패 시 후속 작업을 중단한다.

아래 명령으로 대기 및 실행 이력을 확인한다. 학습별 로그와 PID는 같은 폴더 하위의 `logs_20270101_181835/`에 기록된다.

```bash
ssh gpu
cd /workspace/users/jiwoo/fold_glasses_paired_eval/replicate_s1_s2_20270101
tmux ls
tail -n 30 schedule_2100.log
```

서버 CPU 테스트 13개가 통과했다. 별도 MuJoCo 통합 검사는 생략했다. 시각 대기 및 메모리 부족 후 재확인은 모의 환경에서 검증했다.
