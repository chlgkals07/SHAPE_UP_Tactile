# policy_runner

정책 서버(π0.5, GR00T N1.7, FTP-1. openpi websocket 프로토콜)를 OMY + LEAP rig 에 붙이는 실행기.
녹화기(`tactile_rec`)와 같은 규칙으로 팔·손·카메라를 정렬해 서버에 보낸다. 받은 action chunk 는 30 Hz 격자에서 K 행씩 실행한다.

- 관측: 각 stream 에서 `t_obs` 까지 도착한 샘플만 쓴다. 시각 규칙(recv / mono src, `latency_ms`), 손 feedback 필터, 이미지 JPEG 왕복이 녹화기 변환과 같다. 그래서 학습 데이터와 bit 단위로 같은 입력이 나간다.
- 촉각: manifest 에 `tactile` 이 있으면 그 위치의 taxel 힘(N)도 보낸다. 데이터셋의 `observation.tactile.distributed` 와 같은 값이다. 이때 촉각 보드가 필수 스트림이 되어, 끊기면 요청을 멈춘다. 영점은 켜기 전에 잡는다.
- 실행: 요청 1개만 기다린다. 받은 chunk 는 다음 tick 에 채택해 K 행을 보내고, 다 보내면 다음 요청을 한다. 늦은 행은 건너뛰고 기록하며, 밀린 행을 몰아 보내지 않는다.
- 안전: 받은 chunk 는 늦어도 실행한다(openpi 예제와 같음). NaN·모양 오류·서버 오류, 재연결한 서버의 manifest 불일치, 연속 실패, 관측 실패 지속은 FAULT 로 간다. FAULT 는 reset 해야만 풀린다. 관절 범위·속도 제한은 실행기가 아니라 장치 제어기(LEAP 드라이버의 clip·slew)가 맡는다.
- 손: `mode: hand` 이면 `leap_teleop --source policy` 에 UDP(deg)로 보낸다. USB 는 `leap_teleop` 만 연다. 팔 명령은 아직 없다.
- 모든 판단은 `traces/*.jsonl` 에 남는다. `audit/audit_trace.py` 가 그 trace 를 독립적으로 검사한다.

## 환경

uv + `policy_runner/.venv` (Python 3.12, `.python-version`). recorder 를 editable 로 쓴다.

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
- `mode: hand` 는 `run --allow-hand` 가 있어야 시작한다. 받는 쪽은 `python3 -m leap_teleop.cli --source policy --safe-pose fist --record-udp [--dry-run]`. dry-run 이면 LEAP 을 건드리지 않고 명령값을 손 자세로 돌려보낸다.
- 가짜 서버 고장 주입: `--jitter-ms`, `--nan-every N`, `--bad-shape-every N`, `--stall-every N`, `--drop-every N`, `--error-every N`.
- Control Hub: "모델 실행" 페이지. 위쪽 띠에서 `policy_server`(π0.5), `policy_server_gr00t`, `policy_server_ftp1`, `policy`, `leap_policy`, `policy_fake_server` 를 켜고 끈다.

### 화면

- 프롬프트: READY 에서만 바꿀 수 있다. 실행기를 다시 켜면 rig 의 `session.text` 로 돌아간다.
- 카메라: 실시간 영상과 마지막으로 서버에 보낸 영상.
- 관절: 실측, 실행한 명령, 받은 chunk 의 남은 예측. 대기 중에는 마지막 명령 값을 그린다.
- 에피소드: 시작부터 정지·FAULT·실행기 종료까지가 하나다. 성공/실패와 메모는 `<trace.dir>/episodes.jsonl` 에 추가로 쓴다. 같은 id 가 여러 줄이면 마지막 줄이 맞다.

### 모델 서버 (5080 PC, 미검증)

모델 서버는 [SHAPE_UP_Policy](https://github.com/sehwa118/SHAPE_UP_Policy) repo 에 있다. π0.5, GR00T N1.7, FTP-1 이 같은 [규격](../docs/policy-contract.md)으로 답한다.

1. `~/SHAPE_UP_Policy` 에 clone 하고 `scripts/setup.sh pi05` (또는 `gr00t_n17`, `ftp1`) 를 실행한다. 다른 위치면 `SHAPE_UP_POLICY` 로 지정한다. 환경 변수는 Hub 를 띄우는 셸에 있어야 한다.
2. 그 repo 의 `deployments/<모델>.yaml` 에 체크포인트를 적고, `policy-server manifest` 로 이쪽 manifest 를 만든다. π0.5 는 `config/manifest.yaml`, GR00T 는 `config/manifest.gr00t_n17.yaml`, FTP-1 은 `config/manifest.ftp1.yaml` 이다.
3. Hub 에서 그 모델의 서버를 켜고, "준비됨"이 되면 `policy` 를 켠다. GR00T 나 FTP-1 이면 `policy` 의 "… 로 실행" 옵션을 켠다.

명령줄에서는 `--manifest` 로 모델을 바꾼다: `policy-runner run config/runner.yaml --manifest config/manifest.gr00t_n17.yaml`.

π0.5 의 `XLA_PYTHON_CLIENT_MEM_FRACTION` 은 0.6 이다(`deployments/pi05.yaml`). π0.5 추론은 JAX 할당 기준 최대 6.4 GiB 였다(RTX PRO 6000 에서 14 GB 로 제한, 2026-12-24).
첫 추론은 컴파일 때문에 오래 걸린다. 서버는 이것을 끝낸 뒤에 포트를 연다. 결과는 `JAX_COMPILATION_CACHE_DIR` 에 남아 다음부터 빨라진다.
서버가 컴파일하는 동안 ping 에 답하지 못하므로 클라이언트는 ping 을 끈다. 응답 제한은 `infer_timeout_ms`, `warmup_timeout_s` 가 맡는다.

## 평가

```bash
./audit/run_all.sh                                   # 수락 테스트 + leap_teleop + control_hub + ruff + 의도적 버그
uv run python audit/audit_trace.py traces/<file>.jsonl
uv run python audit/summary.py traces/<file>.jsonl
uv run python audit/soak.py --seconds 60             # 실행 중인 runner 를 FAULT 마다 reset 하며 돌린다
```

결과: [docs/results/2026-11-21-policy-runner-eval.md](../docs/results/2026-11-21-policy-runner-eval.md). 설계와 결정: [계획](../docs/superpowers/plans/2026-11-20-policy-runner.md). 전체 흐름 설명: [시스템 가이드](../docs/policy-runner-guide.html).
