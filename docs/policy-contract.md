# 정책 서버 규격

로봇 쪽(`policy_runner`)과 모델 쪽([SHAPE_UP_Policy](https://github.com/sehwa118/SHAPE_UP_Policy))이 지키는 입출력 규격이다.
모델마다 다른 형식은 모델 쪽 어댑터가 바꾼다. 로봇 쪽은 이 규격만 안다.

코드: 로봇 쪽 `policy_runner/src/policy_runner/{manifest,chunk,align_obs,wire}.py`, 모델 쪽 `common/src/policy_server/contract.py`.

## 연결

openpi 의 websocket 프로토콜을 쓴다(기본 `ws://127.0.0.1:8000`).

1. 연결되면 서버가 먼저 `{"manifest": {...}}` 를 보낸다.
2. 요청 하나에 응답 하나를 보낸다. 둘 다 msgpack 이다.
3. 오류가 나면 서버가 traceback 을 문자열로 보내고 연결을 닫는다.
4. `GET /healthz` 는 200 을 돌려준다.

## 요청

| 키 | 값 |
|---|---|
| `state` | `float32[22]`, rad. 팔 6 + LEAP 16 의 실측값 |
| `images` | `{카메라 이름: uint8[H, W, 3]}`, RGB, 회전 보정 후. `cam_wrist` 424×240, `cam_ext` 480×640 (높이×너비) |
| `prompt` | 문자열 |
| `tactile` | `{위치: float32[taxel 수, 3]}`, Fx Fy Fz, 단위 N, 센서 좌표. **manifest 에 `tactile` 이 있을 때만** 들어간다 |

`tactile` 은 데이터셋의 `observation.tactile.distributed` 와 같은 값이다. 요청 시각까지 도착한 마지막 샘플을 쓴다.
변환(`respread`)은 몰려 온 샘플의 시각을 앞당기므로, 요청 시각 직후에 도착한 샘플을 고를 수 있다. 실행 중에는 볼 수 없는 샘플이라 그만큼(한 번에 몰려 온 묶음 이내) 차이 날 수 있다.
촉각 영점은 실행기가 잡지 않는다. 켜기 전에 녹화할 때와 같은 방법으로 잡는다.

## 응답

| 키 | 값 |
|---|---|
| `actions` | `float[pred_horizon, 22]`, rad. **절대 관절 목표**. 순서는 `state` 와 같다. 한 행이 1/fps 초다 |
| `server_timing` | `{"infer_ms": ...}` (선택) |

모델이 상대값으로 학습했더라도 서버가 절대값으로 되돌려 보낸다.
학습 데이터의 action 은 팔은 leader 의 관절값, 손은 모터에 보낸 값(`hand_action: sent`)이다.

## manifest

실행기는 연결할 때마다 아래 값을 자기 manifest 와 비교하고, 하나라도 다르면 실행하지 않는다.

| 키 | 뜻 |
|---|---|
| `schema_version` | 1 |
| `joint_names` | 관절 22개의 이름과 순서 |
| `fps` | 30 |
| `pred_horizon` | 한 번에 예측하는 행 수. π0.5 는 50, GR00T N1.7 은 40, FTP-1 은 32 |
| `cameras` | `[cam_wrist, cam_ext]`. 순서까지 같아야 한다 |
| `mount` | LEAP 장착 방식. 지금은 `stock` |
| `hand_action` | `sent` |
| `checkpoint` | 사람이 알아볼 checkpoint 이름 |
| `norm_stats_id` | 학습에 쓴 데이터셋 이름 |
| `tactile` | (선택) `{위치: taxel 수}`. 촉각을 쓰는 모델만 적는다. 없으면 촉각을 보내지 않는다 |

manifest 는 손으로 쓰지 않고 SHAPE_UP_Policy 의 `policy-server manifest deployments/<이름>.yaml` 로 만든다.

## 아직 규격에 없는 것

- **촉각 이력과 합력:** 지금은 현재 시점의 taxel 힘만 보낸다. 보드가 따로 재는 합력, 90 Hz 이력, 모터 전류가 필요한 모델이 생기면 추가한다.
- **팔 명령과 안전 제한:** `policy_runner` 는 아직 손 명령만 보낸다. 팔 관절 범위와 속도를 어디에서 제한할지 정한 뒤에 추가한다.
