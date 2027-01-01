# 2026-12-29 π0.5 추론 분석 데이터

팔 진동·추종 지연과 LEAP 검지·약지 PIP 초과 분석에 사용한 수치 기록이다. 재현할 때는 [현장 시험 결과](../../../docs/field-test/2026-12-29-pi05-inference-issues.md)의 에피소드 범위와 계산 방법을 따른다. 아카이브에는 이후 실행도 담겨 있다.

## 다운로드와 압축 해제

`analysis.tar.xz`와 `SHA256SUMS`를 같은 디렉터리에 내려받는다.

```sh
sha256sum -c SHA256SUMS
tar -xJf analysis.tar.xz
```

## 디렉터리 구성

| 아카이브 경로 | 내용 |
|---|---|
| `traces/*.jsonl` | 12월 29일 dry-run 및 실물 실행 기록. `episodes.jsonl`에서 체크포인트, 실행 모드, 시각, 종료 사유와 원본 파일을 확인할 수 있다. |
| `traces/offline/2026-12-29_172114/` | 해당 시각의 오프라인 실행 로그와 에피소드 목록 |
| `traces/offline/pip_20261229/` | 16,036프레임의 PIP 학습 분포, 학습 장면 재추론 결과, 입력 각도 변경 실험, 17시 42분 실행 비교 CSV |
| `training/session_*/ep_*/` | 12월 28일 컵 집기 학습 에피소드 30개에서 추출한 원본 `arm_action.npz`, `arm_state.npz`, `hand.npz` 및 선별한 에피소드 메타데이터 |
| `arm-controller-events.log` | 관절 컨트롤러 주기, 보간, 모터 프로파일과 통신 경고 관련 로그 발췌 |

훈련 세션 이름은 `session_01`과 `session_02`로 치환했다. 카메라·음성·글러브·촉각 원본, 내부 장비 설정과 모델 가중치는 포함 범위에서 제외했다.

## 단위와 시각

- 추론 `send.action`과 `feedback.arm_*_rad`는 rad다. `send.unfiltered_action`은 청크 연결 후 실행기 평활화와 손 관절 제한을 적용하기 전 목표다. 19시 실행 기록에 포함된다.
- `feedback.hand_pos_deg`와 PIP CSV의 각도는 도 단위다. 학습 원본 NPZ의 팔 `pos`는 rad, 손 `pos`, `sent`, `cmd`는 도 단위다. 손 학습 목표는 `sent`다.
- JSONL의 `t_ns`와 NPZ의 `t_recv_ns`는 각 실행·녹화 호스트의 단조 시각(ns)이다. 서로 다른 실행의 절댓값을 직접 비교하지 않는다. 학습 에피소드의 `start`에는 단조 시각과 벽시계 시각이 함께 있고, 컨트롤러 발췌에는 Unix 타임스탬프가 있다.
