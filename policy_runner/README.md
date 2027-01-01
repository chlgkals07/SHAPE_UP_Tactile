# policy_runner

π0.5 정책 서버(openpi websocket 프로토콜)를 OMY + LEAP rig 에 붙이는 실행기.
녹화기(`tactile_rec`)와 같은 규칙으로 팔·손·카메라를 정렬해 서버에 보낸다. 받은 action chunk 는 30 Hz 격자에서 K 행씩 실행한다.

- 관측: 각 stream 에서 `t_obs` 까지 도착한 샘플만 쓴다. 시각 규칙(recv / mono src, `latency_ms`), 손 feedback 필터, 이미지 JPEG 왕복이 녹화기 변환과 같다. 그래서 학습 데이터와 bit 단위로 같은 입력이 나간다.
- 실행은 아래의 선행 요청 설정을 따른다. 늦은 행은 건너뛰고 기록하며, 밀린 행을 몰아 보내지 않는다.
- NaN·모양 오류·서버 오류, 재연결한 서버의 manifest 불일치, 연속 실패, 관측 실패 지속은 FAULT 로 간다. FAULT 는 reset 해야만 풀린다.
- `hand`와 `live` 모드는 손 명령을 `leap_teleop --source policy` 에 UDP(deg)로 보낸다. USB 및 손 관절 범위·속도 제한은 LEAP 드라이버가 맡는다. `arm`과 `live` 모드는 OMY 팔의 상태, 시작 점프, 관절 범위와 스텝을 검사한다.
- 모든 판단은 `traces/*.jsonl` 에 남는다. `audit/audit_trace.py` 가 그 trace 를 독립적으로 검사한다.

## 에피소드 시작 자세

`hand`와 `live`에서 **시작**을 누를 때마다 실행기가 `PREGRASP`로 들어간다. LEAP의 대기 자세 옵션과 별개로 [postures.yaml](../user_pc/config/postures.yaml)의 `pregrasp`를 손에 보낸다. 이 단계에서 팔 명령과 에피소드 추론은 대기한다. 실행기 기동 시 합성 입력을 쓰는 서버 워밍업은 별도로 진행한다.

```yaml
pregrasp:
  postures: ../../user_pc/config/postures.yaml
  tolerance_deg: 5.0
  settle_ms: 200
  timeout_ms: 5000
```

- 설정 경로는 `runner.yaml` 기준이다. 손 명령을 보내기 전에 최신 실측값과 드라이버의 전송값을 확인한다. `leap_teleop --dry-run`의 모의 피드백으로는 통과할 수 없다. 손을 제어하지 않는 `dry_run`과 `arm`은 이 단계를 건너뛴다.
- 첫 복귀 명령 이후 LEAP가 `live`로 목표를 받고 16개 관절의 실측 오차가 모두 ±5° 이내인 상태가 200ms 지속되면 첫 추론을 요청한다. 유지 시간은 송신 측 측정 시각으로 계산한다. 관절 하나라도 범위를 벗어나거나 피드백이 끊기면 다시 센다. 신선도 기준은 `observation.max_age_ms.hand`로 기본 100ms다.
- 실행기 화면에서 최대 오차 관절, 유지 시간과 남은 시간을 확인할 수 있다. 복귀 중에도 **정지**로 취소할 수 있다. 5초 내에 확인되지 않으면 `FAULT`로 정지한다. 첫 모델 입력과 첫 동작 직전에도 자세를 확인한다. 오류 원인을 확인한 뒤 **리셋**과 **시작**을 누르면 처음부터 확인한다.

## 선행 요청과 청크 전환

```yaml
execution:
  mode: dry_run
  exec_horizon: 10
  prefetch_steps: 4
  chunk_mode: blend
  blend_steps: 3
  ensemble_decay: 0.5
  smoothing_alpha: 0.5
```

- 30 Hz에서 0~9행을 실행한다. 6행을 보낸 직후 다음 관측과 추론을 한 번 요청한다. 응답은 전환 시점까지 보관한다. 준비됐으면 9행 다음 틱에 새 청크를 바로 시작한다.
- 선행 요청을 켜면 첫 청크를 포함해 관측 기준 시각부터 채택까지의 시간을 가장 가까운 틱 수로 반올림해 시작 행을 정한다. 예를 들어 4틱이면 모델의 4~13행을 실행한다. 실행 기록의 `row`는 0부터 세고 `source_row`는 원본 예측의 행이다.
- 기본 `blend`는 연속 전환에서만 이전 계획의 미실행 구간과 새 계획의 같은 시점 목표를 섞는다. 3행일 때 새 목표 비중은 25%, 50%, 75%이고 이후 100%다. 팔은 전환 시 혼합 전 첫 목표와 실제 명령 모두 검사한다.
- 응답이 늦으면 HOLD에서 새 명령 없이 기다린다. 복귀 시 이전 계획을 섞지 않는다. 선행 요청 모드에서 채택 시 관측 나이가 K틱 이상이거나 보정 후 K행이 남지 않으면 FAULT로 정지한다. 정지한 실행의 미완료 요청은 폐기한다.
- `prefetch_steps`와 `blend_steps`는 각각 0 이상 K 미만의 정수다. 기본 방식에서 K와 선행·혼합 행 수의 합은 예측 길이 이하여야 한다. 두 값을 생략하거나 모두 0으로 두면 기존 순차 실행을 사용한다. 혼합은 선행 요청을 켠 경우만 지원한다.

### Temporal Ensembling 비교

`check`와 `run`에서 `--chunk-mode blend` 또는 `--chunk-mode temporal`로 해당 실행의 설정만 바꾼다. 생략하면 YAML의 `execution.chunk_mode`를 사용한다. 기존 설정 파일은 `blend`로 동작한다.

```bash
uv run policy-runner check config/runner.example.yaml --chunk-mode temporal
uv run policy-runner run config/runner.yaml --mode dry_run --chunk-mode blend
# 위 실행기를 종료한 뒤 같은 서버로 비교
uv run policy-runner run config/runner.yaml --mode dry_run --chunk-mode temporal
```

- `temporal`은 3행 혼합을 대체한다. 선행 요청이 켜져 있고 예측 길이가 K와 선행 행 수의 합보다 커야 한다. 50행 예측, 10행 실행, 6행 직후 요청은 동일하다. 서버에 추가 요청을 보내지 않는다.
- 각 청크의 지연을 보정한 뒤 같은 실행 시점의 원본 목표 22축을 가중평균한다. 예를 들어 시작 행이 3, 4, 4이면 세 번째 청크의 첫 명령에 첫 청크 23행, 두 번째 14행, 세 번째 4행이 참여한다. 이미 혼합한 값을 다시 평균하지 않는다.
- 최신 청크부터 가중치는 `1, d, d², ...`이며 `d = ensemble_decay`의 기본값은 0.5다. 1이면 균등 평균이다. 0보다 크고 1 이하여야 한다. 해당 행이 남은 청크만으로 매번 정규화한다. 정상 전환에서 시작 행이 모두 4라면 이력이 쌓인 뒤 0~5행은 5개, 6~9행은 4개가 참여한다.
- HOLD·정지·FAULT에서 이력을 비운다. 틱 누락 시 현재 청크의 원본만 남긴다. 팔은 평균에 들어가는 각 목표도 검사하므로 오래된 예측이 크게 어긋나면 FAULT가 발생할 수 있다. 혼합 후 손 제한과 EMA 설정은 두 방식에서 같다.
- `episodes.jsonl`과 trace의 `config`에 `chunk_mode`, `ensemble_decay`가 남는다. `temporal`은 `chunk.blended=0`이며 `send.ensemble_count`가 실제 참여 청크 수다. 평가 화면은 같은 체크포인트·실행 모드·프롬프트에서 판정한 결과를 방식별로 집계한다. 결합 방식이 기록되지 않은 과거 결과는 전체 집계에만 포함한다. 모터 프로파일, EMA, 가중치는 별도 구분하지 않으므로 비교 중에는 고정한다.

### 명령 평활화와 진단

청크를 혼합한 뒤 매 틱 팔과 손의 목표에 지수 이동 평균을 적용한다. `smoothing_alpha`는 새 목표의 비중이다. 0.5에서는 직전 출력과 새 목표를 절반씩 섞으며, 등속 구간의 추종 지연은 30Hz에서 약 33ms다. 생략하거나 1로 두면 꺼진다. 연속 청크는 필터 상태를 공유하고 HOLD, 틱 누락, 정지, FAULT 시 초기화한다. 시작 자세 복귀와 팔 정지 명령은 평활화하지 않는다.

평활화가 켜진 경우 드라이버와 같은 LEAP 관절 범위를 손 목표에 먼저 적용한다. 초과분이 필터에 남아 손을 펼 때 출발이 늦어지는 현상을 줄인다. 실행기 화면의 ‘평활화 전 범위 제한’은 현재 에피소드에서 제한된 행 수와 최대 초과량, 해당 관절을 표시한다. 드라이버의 최종 범위와 속도 검사는 그대로 유지한다.

trace의 `send.hand_clip_joint`와 `send.hand_clip_deg`는 제한이 발생한 행에서 초과량이 가장 큰 관절과 초과 각도를 기록한다. 평활화가 켜진 경우 trace의 `send.unfiltered_action`은 혼합 직후 목표, `send.action`은 평활화 후 드라이버로 전달한 목표다. 둘 다 rad 단위다. `feedback`에는 각 틱의 최신 팔 실측 및 발행값(rad), 손 실측 및 제한 후 모터 명령(deg)을 시각과 함께 남긴다. 실측값이 같은 틱 명령에 대한 응답이라는 보장은 없다.

## 환경

uv + `policy_runner/.venv` (Python 3.12, `.python-version`). 녹화기와 LEAP 드라이버의 관절 범위를 공유하기 위해 `../recorder`와 `../user_pc`를 editable로 설치한다. 실행기는 USB를 직접 열지 않는다.

```bash
cd policy_runner
uv sync --extra dev
```

openpi-client 패키지는 쓰지 않는다. 그 패키지는 `numpy<2` 를 요구한다. wire 코덱만 `wire.py` 로 옮겼다 (Apache-2.0, 출처 표기).

## 사용

```bash
uv run policy-runner check config/runner.fake.yaml                  # 설정·rig·manifest 대조
uv run policy-runner fake-server --manifest config/manifest.fake.yaml --delay-ms 150
uv run policy-runner run config/runner.fake.yaml                    # UI http://127.0.0.1:8810
uv run policy-runner probe config/runner.fake.yaml --count 20      # 왕복 시간과 응답 검사
```

- 실제 rig: `config/runner.example.yaml` 과 `manifest.example.yaml` 을 `runner.yaml` / `manifest.yaml` 로 복사한다. 그다음 서버 주소와 checkpoint 정보를 채운다.
- [Control Hub의 실행 모드 메뉴](../control_hub/README.md#모델-실행-모드-바꾸기)에서 모드를 선택한다. Hub는 기본으로 `--mode dry_run`을 전달한다. CLI의 `check`와 `run`은 `--mode` 생략 시 `runner.yaml`의 `execution.mode`를 사용한다.
- 손은 `--allow-hand`, 팔은 `--allow-arm`, `live`는 두 옵션 모두 필요하다. 손 명령을 받는 쪽은 `python3 -m leap_teleop.cli --source policy --safe-pose pregrasp --release-timeout 5 --record-udp`이다.
- 가짜 서버 고장 주입: `--jitter-ms`, `--nan-every N`, `--bad-shape-every N`, `--stall-every N`, `--drop-every N`, `--error-every N`.
- Control Hub: "모델 실행" 페이지. 위쪽 띠에서 `policy_server`(π0.5), `policy`, `leap_policy`, `policy_fake_server` 를 켜고 끈다.

### 화면

- 프롬프트: READY 에서만 바꿀 수 있다. 실행기를 다시 켜면 rig 의 `session.text` 로 돌아간다.
- 카메라: 실시간 영상과 마지막으로 서버에 보낸 영상.
- 관절: 실측, 실행한 명령, 받은 chunk 의 남은 예측. 대기 중에는 마지막 명령 값을 그린다.
- 에피소드: 시작부터 정지·FAULT·실행기 종료까지가 하나다. 성공/실패와 메모는 `<trace.dir>/episodes.jsonl` 에 추가로 쓴다. 같은 id 가 여러 줄이면 마지막 줄이 맞다.

### 이 PC 에서 모델 서버 켜기 (5080 PC, 미검증)

1. openpi-RLT `feat/omy-leap` 를 `~/openpi-RLT` 에 clone 하고 `uv sync` 한다. 다른 위치면 `OPENPI_DIR` 로 지정한다.
2. 체크포인트 디렉터리(`params/`, `assets/<asset_id>/norm_stats.json`)를 두고 `OMY_LEAP_CKPT` 로 지정한다. 환경 변수는 Hub 를 띄우는 셸에 있어야 한다.
3. Hub 의 `policy_server` 를 켜고, "준비됨"이 되면 `policy` 를 켠다.

`XLA_PYTHON_CLIENT_MEM_FRACTION` 기본값은 0.6 이다. π0.5 추론은 JAX 할당 기준 최대 6.4 GiB 였다(RTX PRO 6000 에서 14 GB 로 제한, 2026-12-24).
첫 요청은 컴파일 때문에 오래 걸린다. 결과는 `JAX_COMPILATION_CACHE_DIR` 에 남아 다음부터 빨라진다.
서버가 컴파일하는 동안 ping 에 답하지 못하므로 클라이언트는 ping 을 끈다. 응답 제한은 `infer_timeout_ms`, `warmup_timeout_s` 가 맡는다.

## 평가

```bash
./audit/run_all.sh                                   # 수락 테스트 + leap_teleop + control_hub + ruff + 의도적 버그
uv run python audit/audit_trace.py traces/<file>.jsonl
uv run python audit/summary.py traces/<file>.jsonl
uv run python audit/soak.py --seconds 60             # 실행 중인 runner 를 FAULT 마다 reset 하며 돌린다
```

결과: [docs/results/2026-11-21-policy-runner-eval.md](../docs/results/2026-11-21-policy-runner-eval.md). 설계와 결정: [계획](../docs/superpowers/plans/2026-11-20-policy-runner.md). 전체 흐름 설명: [시스템 가이드](../docs/policy-runner-guide.html).
