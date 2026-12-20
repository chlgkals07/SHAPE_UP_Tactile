#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
if [ -x .venv/bin/control-hub ]; then export PATH="$PWD/.venv/bin:$PATH"; fi
src=config/hub.yaml
[ -f "$src" ] || src=config/hub.example.yaml
tmp=$(mktemp "$PWD/config/.manus-XXXXXX.yaml")
trap 'rm -f "$tmp"' EXIT
python3 - "$src" "$tmp" <<'PY'
from pathlib import Path
import sys
s=Path(sys.argv[1]).read_text()
for key in ['processes:', 'profiles:']:
    if s.count('\n'+key+'\n')!=1:
        raise SystemExit('Expected standard Hub YAML sections: '+key)
s=s.replace('\nprocesses:\n','''
processes:
  manus_capture:
    title: Manus 단독 녹화 서버
    group: User PC
    env: teleop
    requires: [manus]
    cmd: python3 "{repo}/control_hub/manus/capture.py"
    ready: {log: "MANUS_CAPTURE_READY"}
    confirm_stop: ["현재 녹화의 저장 결과를 확인했습니다."]
    help: "준비되면 이 PC에서 http://127.0.0.1:8811/ 열기. 녹화가 끝난 뒤 서버를 끈다."
''').replace('\nprofiles:\n','''
profiles:
  - id: manus_only
    title: Manus 단독
    help: "오른손 전용. 보정이 필요할 때만 편 손/주먹 기록을 실행한다."
    steps:
      - {note: 글러브 연결, detail: "Dashboard 종료 후 Manus 노드를 시작한다."}
      - manus
      - {section: 보정이 필요할 때만}
      - leap_glovecal
      - {section: 단독 녹화}
      - manus_capture
''')
Path(sys.argv[2]).write_text(s)
PY
control-hub validate --config "$tmp"
control-hub serve --config "$tmp"
