# 3구 풋 페달 (PCsensor FootSwitch) 사용 가이드

Control Hub가 `/dev/input/by-id/usb-PCsensor_FootSwitch-event-kbd`를 Linux `evdev` + `EVIOCGRAB`으로 직접 점유해 읽습니다.

- 브라우저·터미널 등 **어느 창에 포커스가 있든 항상 동작**합니다.
- 페달을 밟아도 다른 창이나 에디터에 `a`, `b`, `c` 같은 문자가 입력되지 않습니다.
- 길게 밟기·더블탭 같은 안전 제스처를 소프트웨어에서 처리하므로 페달 펌웨어를 별도로 재설정할 필요가 없습니다.

## 1. 최초 1회 권한 설정 (udev)

일반 사용자 계정(`plugdev` 그룹 또는 로그인 세션)이 `evdev`를 읽을 수 있도록 규칙을 설치합니다.

```bash
sudo cp control_hub/udev/99-pcsensor-footswitch.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
```

연결 및 권한 확인:

```bash
cd control_hub
.venv/bin/control-hub pedal status
```

## 2. 페달 키 확인 / 학습

공장 기본값은 보통 좌/중/우 = `a / b / c`이지만, 다른 키로 설정돼 있다면 아래 명령으로 바로 확인·학습할 수 있습니다.

```bash
# 실시간 키 확인
.venv/bin/control-hub pedal probe

# 좌 → 중 → 우 순서로 밟아 hub.yaml 조각 생성
.venv/bin/control-hub pedal learn
```

## 3. 기본 3구 동작 (역할 분리형)

| 페달 | 녹화기 상태 | 짧게 밟기 | 길게 밟기 |
|---|---|---|---|
| **좌** (`a`) | 대기 (`idle`) | **녹화 시작** (즉시) | - |
| **좌** (`a`) | 녹화 중 (`recording`) | **녹화 정지** → 검토 (즉시) | - |
| **좌** (`a`) | 검토 (`review`) | 무시 (실수 방지 안내) | - |
| **중** (`b`) | 검토 (`review`) | **성공 저장** *(스트림 문제 있으면 1회 경고 후 2회차 저장)* | **버리기** (`0.9초`, 설정으로 실패 저장 변경 가능) |
| **중** (`b`) | 녹화 중 (`recording`) | 무시 (실수 방지) | **중단하고 버리기** (`0.9초`) |
| **중** (`b`) | 대기 (`idle`) | 무시 | **촉각 영점 보정** (`1.2초`) |
| **우** (`c`) | 대기 / 검토 | 안내 (스침 방지) | **팔 `pose_3` 복귀** (`1.0초`) |
| **우** (`c`) | 녹화 중 (`recording`) | 차단 | 차단 |

- **원스톱 모드**: Control Hub **녹화** 탭 상단의 `풋 페달` 버튼을 열어 **"성공 저장 후 바로 pose_3 복귀"**를 켜거나 `hub.yaml`에서 `save_and_return: true`로 설정하면, 가운데 페달 짧게 한 번으로 성공 저장과 `pose_3` 복귀를 연속 실행합니다.
- **일시 잠금**: 작업 중 케이블을 만지거나 자리를 비울 때 UI의 **일시 잠금** 버튼으로 페달 입력을 잠글 수 있습니다.

## 4. `hub.yaml` 설정 예시

```yaml
pedal:
  enabled: true
  device: /dev/input/by-id/usb-PCsensor_FootSwitch-event-kbd
  grab: true
  keys:
    left: a
    middle: b
    right: c
  long_press_s: 0.9
  zero_press_s: 1.2
  return_press_s: 1.0
  return_confirm: long_press       # long_press | double_tap
  middle_long_action: discard      # discard | save_failure
  save_and_return: false
  return_process: arm_return_pose3
```
