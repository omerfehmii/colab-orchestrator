from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def is_remote_target(target: str) -> bool:
    return ":" in target and not target.startswith(("/", ".", "~"))


def rclone_cmd(*args: str) -> list[str]:
    return ["rclone", "--retries", "1", "--low-level-retries", "1", *args]


def copy_tree(src: Path, dst: Path, *, shutil_module=shutil, subprocess_module=subprocess) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    if shutil_module.which("rsync"):
        subprocess_module.run(["rsync", "-a", f"{src}/", f"{dst}/"], check=True)
        return
    for path in src.rglob("*"):
        rel = path.relative_to(src)
        out = dst / rel
        if path.is_dir():
            out.mkdir(parents=True, exist_ok=True)
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil_module.copy2(path, out)


def copy_to_target(
    src: Path,
    target: str,
    *,
    shutil_module=shutil,
    subprocess_module=subprocess,
) -> None:
    if is_remote_target(target):
        if not shutil_module.which("rclone"):
            raise RuntimeError("rclone is required to upload to a remote target")
        subprocess_module.run(rclone_cmd("copyto", str(src), target), check=True)
        return
    dst = Path(target).expanduser()
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil_module.copy2(src, dst)


def copy_from_target(
    source: str,
    dst: Path,
    *,
    shutil_module=shutil,
    subprocess_module=subprocess,
) -> None:
    if is_remote_target(source):
        if not shutil_module.which("rclone"):
            raise RuntimeError("rclone is required to pull from a remote target")
        dst.mkdir(parents=True, exist_ok=True)
        subprocess_module.run(rclone_cmd("copy", source, str(dst)), check=True)
        return
    src_path = Path(source).expanduser()
    if not src_path.exists():
        raise FileNotFoundError(f"source not found: {src_path}")
    copy_tree(src_path, dst, shutil_module=shutil_module, subprocess_module=subprocess_module)
