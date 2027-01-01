"""control-hub serve | validate | status | pedal"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from control_hub.checks import CheckRunner
from control_hub.config import ConfigError, load_config
from control_hub.foot_pedal import (
    DEFAULT_DEVICE,
    KEY_DOWN,
    KEY_UP,
    UDEV_RULE_HINT,
    key_name,
    probe_device_status,
    read_raw_key_events,
    short_key_label,
)
from control_hub.supervisor import STATE_LABEL, Supervisor
from control_hub.tmux import Tmux


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="control-hub", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="웹 UI 를 띄운다")
    serve.add_argument("--config", required=True, type=Path)
    serve.add_argument("--host", help="바인드 주소 (기본: 설정의 ui.host, 127.0.0.1)")
    serve.add_argument("--port", type=int, help="포트 (기본: 설정의 ui.port, 8700)")
    validate = sub.add_parser("validate", help="설정 파일만 검사한다")
    validate.add_argument("--config", required=True, type=Path)
    status = sub.add_parser("status", help="프로세스와 점검 상태를 한 번 출력한다")
    status.add_argument("--config", required=True, type=Path)

    pedal = sub.add_parser("pedal", help="3구 풋 페달 연결·키 확인 도구")
    psub = pedal.add_subparsers(dest="pedal_cmd", required=True)
    for name, help_text in (
        ("status", "풋 페달 장치 연결과 읽기 권한을 확인한다"),
        ("probe", "페달을 밟을 때마다 키 이름과 누른 시간을 실시간 출력한다"),
        ("learn", "좌/중/우 페달 키를 순서대로 학습해 hub.yaml 조각을 출력한다"),
    ):
        p = psub.add_parser(name, help=help_text)
        p.add_argument(
            "--device", default=DEFAULT_DEVICE, help=f"입력 장치 경로 (기본: {DEFAULT_DEVICE})"
        )
        p.add_argument("--config", type=Path, help="설정 파일의 pedal.device 를 사용한다")
        if name != "status":
            p.add_argument("--no-grab", action="store_true", help="EVIOCGRAB 을 걸지 않는다")
    return parser


def _pedal_command(args: argparse.Namespace) -> int:
    device = args.device
    if args.config is not None:
        try:
            device = load_config(args.config).pedal.device
        except ConfigError as exc:
            print(f"설정 오류: {exc}", file=sys.stderr)
            return 2

    info = probe_device_status(device)
    if args.pedal_cmd == "status":
        print(f"상태: {info['status']}")
        print(f"경로: {info['device']}")
        if info["resolved"]:
            print(f"실제: {info['resolved']}")
        print(f"설명: {info['detail']}")
        if info.get("fix"):
            print(f"\n권한 설정 명령:\n  {info['fix']}")
        return 0 if info["readable"] else 1

    if not info["found"]:
        print(info["detail"], file=sys.stderr)
        return 1
    if not info["readable"]:
        print(info["detail"], file=sys.stderr)
        print(f"권한 설정:\n  {UDEV_RULE_HINT}", file=sys.stderr)
        return 1

    grab = not args.no_grab
    if args.pedal_cmd == "probe":
        print(
            f"풋 페달 모니터 시작: {info['device']} "
            f"(grab={'on' if grab else 'off'}, Ctrl+C 종료)"
        )
        down_at: dict[int, float] = {}
        try:
            for code, value, ts in read_raw_key_events(info["device"], grab=grab):
                name = key_name(code)
                if value == KEY_DOWN:
                    down_at[code] = ts
                    print(f"DOWN  {name:<12} (code={code})", flush=True)
                elif value == KEY_UP:
                    dur = ts - down_at.pop(code, ts)
                    print(f"UP    {name:<12} (code={code}, {dur:.2f}s)", flush=True)
        except KeyboardInterrupt:
            print("\n종료했습니다.")
        return 0

    # learn
    print(f"풋 페달 키 학습: {info['device']} (Ctrl+C 취소)")
    learned: dict[str, tuple[int, str]] = {}
    prompts = (("left", "왼쪽"), ("middle", "가운데"), ("right", "오른쪽"))
    try:
        events = read_raw_key_events(info["device"], grab=grab)
        for slot, label in prompts:
            print(f"  → [{label}] 페달을 한 번 밟았다 떼세요...", flush=True)
            for code, value, _ts in events:
                if value != KEY_DOWN:
                    continue
                if any(existing_code == code for existing_code, _ in learned.values()):
                    print(f"    (이미 등록된 키 {key_name(code)} 입니다. 다른 페달을 밟아주세요)",
                          flush=True)
                    continue
                name = key_name(code)
                learned[slot] = (code, name)
                print(f"    인식됨: {slot} = {name} (code={code})", flush=True)
                break
    except KeyboardInterrupt:
        print("\n취소했습니다.")
        return 130

    print("\nhub.yaml 에 아래 내용을 넣으세요:\n")
    print("pedal:")
    print("  enabled: true")
    print(f"  device: {device}")
    print("  keys:")
    for slot, _ in prompts:
        _code, name = learned[slot]
        print(f"    {slot}: {short_key_label(name).lower()}  # {name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "pedal":
        return _pedal_command(args)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return 2

    if args.command == "validate":
        print(f"정상: 프로세스 {len(cfg.processes)}개, 점검 {len(cfg.checks)}개, "
              f"실행표 {len(cfg.profiles)}개, 장치 {len(cfg.devices)}개")
        return 0

    if not Tmux.available():
        print("tmux 가 없습니다: sudo apt install tmux", file=sys.stderr)
        return 2
    tmux = Tmux(cfg.tmux_socket, cfg.tmux_session)

    if args.command == "status":
        runner = CheckRunner(cfg)
        runner.run_once()
        for pid, info in Supervisor(cfg, tmux, runner.results).status().items():
            title = cfg.processes[pid].title if pid in cfg.processes else "(설정에 없음)"
            print(f"{STATE_LABEL[info['state']]:<6} {pid:<18} {title}")
        print()
        for cid, result in runner.results().items():
            mark = "정상" if result.ok else "실패"
            print(f"{mark:<6} {cid:<18} {cfg.checks[cid].title}  {result.detail}")
        return 0

    import uvicorn

    from control_hub.server import create_app

    host, port = args.host or cfg.ui_host, args.port or cfg.ui_port
    print(f"Control Hub: http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}")
    print(f"터미널로 보기: {tmux.attach_hint()}")
    if host not in ("127.0.0.1", "localhost"):
        print("주의: 로그인이 없습니다. 믿을 수 있는 네트워크에서만 씁니다.")
    uvicorn.run(create_app(args.config, tmux), host=host, port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
