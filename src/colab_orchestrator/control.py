from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Sequence


TERMINAL_STATUSES = {"PASS", "FAIL", "INTERRUPTED"}
DEFAULT_CONTROL_ACTIONS: tuple[str, ...] = ("bootstrap", "run", "stop", "shutdown")
DEFAULT_CONTROL_STAGES: tuple[str, ...] = ("benchmarks", "alpha", "candidates")


def is_rclone_remote(target: str) -> bool:
    return ":" in target and not target.startswith(("/", ".", "~"))


def rclone_cmd(*args: str) -> list[str]:
    return ["rclone", "--retries", "1", "--low-level-retries", "1", *args]


def join_remote(base: str, *parts: str) -> str:
    cleaned = [base.rstrip("/")]
    cleaned.extend(part.strip("/") for part in parts if part)
    return "/".join(cleaned)


def normalize_stage_selection(
    requested: str | Sequence[str] | None,
    *,
    valid_stages: Iterable[str] = DEFAULT_CONTROL_STAGES,
) -> List[str]:
    valid = [str(s).strip() for s in valid_stages if str(s).strip()]
    if not valid:
        raise ValueError("valid_stages must not be empty")
    tokens: List[str] = []
    if requested is None:
        tokens = ["all"]
    elif isinstance(requested, str):
        tokens = [part.strip() for part in requested.split(",") if part.strip()]
    else:
        for item in requested:
            tokens.extend(part.strip() for part in str(item).split(",") if part.strip())
    if not tokens or any(token.lower() == "all" for token in tokens):
        return list(valid)
    seen: set[str] = set()
    out: List[str] = []
    for token in tokens:
        stage = token.strip().lower()
        if stage not in valid:
            raise ValueError(f"unknown stage: {token}")
        if stage in seen:
            continue
        seen.add(stage)
        out.append(stage)
    return out


def control_paths(root: Path | str) -> Dict[str, Path]:
    base = Path(root) / "control"
    return {
        "control_dir": base,
        "command": base / "command.json",
        "status": base / "status.json",
    }


def new_command_id(now: datetime | None = None) -> str:
    ts = now if now is not None else datetime.now(tz=timezone.utc)
    return ts.strftime("%Y%m%dT%H%M%S%fZ")


def build_control_command(
    *,
    action: str,
    stages: str | Sequence[str] | None = None,
    skip_existing: bool = True,
    note: str = "",
    command_id: str | None = None,
    requested_at_utc: str | None = None,
) -> Dict[str, object]:
    action_norm = str(action).strip().lower()
    if action_norm not in DEFAULT_CONTROL_ACTIONS:
        raise ValueError(f"unknown action: {action}")
    payload: Dict[str, object] = {
        "command_id": command_id or new_command_id(),
        "action": action_norm,
        "requested_at_utc": requested_at_utc or datetime.now(tz=timezone.utc).isoformat(),
        "skip_existing": bool(skip_existing),
    }
    if note:
        payload["note"] = str(note)
    if action_norm == "run":
        payload["stages"] = normalize_stage_selection(stages, valid_stages=DEFAULT_CONTROL_STAGES)
    return payload


def control_targets(run_dir: str) -> Dict[str, str]:
    if is_rclone_remote(run_dir):
        control_dir = join_remote(run_dir, "control")
        return {
            "control_dir": control_dir,
            "command": join_remote(control_dir, "command.json"),
            "status": join_remote(control_dir, "status.json"),
        }
    paths = control_paths(Path(run_dir).expanduser())
    return {name: str(path) for name, path in paths.items()}


def read_json(target: str, *, subprocess_module=subprocess) -> Dict[str, object] | None:
    if is_rclone_remote(target):
        try:
            out = subprocess_module.check_output(
                rclone_cmd("cat", target),
                text=True,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            return None
        try:
            payload = json.loads(out)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    path = Path(target)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(payload, dict):
        return payload
    return None


def write_json(
    target: str,
    payload: Dict[str, object],
    *,
    control_dir: str | None = None,
    subprocess_module=subprocess,
) -> None:
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if is_rclone_remote(target):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            handle.write(rendered)
            temp_name = handle.name
        try:
            subprocess_module.run(
                rclone_cmd("copyto", temp_name, target),
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            Path(temp_name).unlink(missing_ok=True)
        return

    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8")


def status_summary(payload: Dict[str, object]) -> str:
    completed = ",".join(str(x) for x in payload.get("completed_stages", [])) or "-"
    pending = ",".join(str(x) for x in payload.get("pending_stages", [])) or "-"
    return "\n".join(
        [
            f"watcher_state: {payload.get('watcher_state', '')}",
            f"active_stage: {payload.get('active_stage', '') or '-'}",
            f"last_command_id: {payload.get('last_command_id', '') or '-'}",
            f"last_command_action: {payload.get('last_command_action', '') or '-'}",
            f"last_command_status: {payload.get('last_command_status', '') or '-'}",
            f"completed_stages: {completed}",
            f"pending_stages: {pending}",
            f"heartbeat_utc: {payload.get('heartbeat_utc', '') or '-'}",
            f"last_error: {payload.get('last_error', '') or '-'}",
        ]
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    send = sub.add_parser("send")
    send.add_argument("--drive_run_dir", required=True)
    send.add_argument("--action", required=True, choices=["bootstrap", "run", "stop", "shutdown"])
    send.add_argument("--stages", action="append", default=None)
    send.add_argument("--note", default="")
    send.add_argument("--skip_existing", dest="skip_existing", action="store_true")
    send.add_argument("--no_skip_existing", dest="skip_existing", action="store_false")
    send.set_defaults(skip_existing=True)

    status = sub.add_parser("status")
    status.add_argument("--drive_run_dir", required=True)
    status.add_argument("--json", action="store_true")

    wait = sub.add_parser("wait")
    wait.add_argument("--drive_run_dir", required=True)
    wait.add_argument("--command_id", required=True)
    wait.add_argument("--timeout_seconds", type=float, default=0.0)
    wait.add_argument("--poll_seconds", type=float, default=10.0)
    wait.add_argument("--json", action="store_true")

    return parser.parse_args(argv)


def send_command(args: argparse.Namespace, *, subprocess_module=subprocess) -> int:
    drive_run_dir = str(args.drive_run_dir)
    paths = control_targets(drive_run_dir)
    payload = build_control_command(
        action=args.action,
        stages=args.stages,
        skip_existing=bool(args.skip_existing),
        note=str(args.note or ""),
    )
    write_json(
        paths["command"],
        payload,
        control_dir=paths["control_dir"],
        subprocess_module=subprocess_module,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def print_status(args: argparse.Namespace, *, subprocess_module=subprocess) -> int:
    payload = read_json(control_targets(str(args.drive_run_dir))["status"], subprocess_module=subprocess_module)
    if payload is None:
        raise FileNotFoundError("status file not found")
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(status_summary(payload))
    return 0


def wait_for_command(args: argparse.Namespace, *, subprocess_module=subprocess) -> int:
    status_path = control_targets(str(args.drive_run_dir))["status"]
    deadline = time.time() + float(args.timeout_seconds) if float(args.timeout_seconds) > 0 else None
    while True:
        payload = read_json(status_path, subprocess_module=subprocess_module)
        if payload is not None and str(payload.get("last_command_id", "")) == str(args.command_id):
            command_status = str(payload.get("last_command_status", "")).upper()
            if command_status in TERMINAL_STATUSES or (
                command_status == "PASS" and str(payload.get("watcher_state", "")).upper() != "RUNNING"
            ):
                if args.json:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(status_summary(payload))
                return 0 if command_status != "FAIL" else 1
        if deadline is not None and time.time() > deadline:
            raise TimeoutError("timed out waiting for command status")
        time.sleep(max(1.0, float(args.poll_seconds)))


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    if args.cmd == "send":
        raise SystemExit(send_command(args))
    if args.cmd == "status":
        raise SystemExit(print_status(args))
    if args.cmd == "wait":
        raise SystemExit(wait_for_command(args))
    raise SystemExit(2)


if __name__ == "__main__":
    main()
