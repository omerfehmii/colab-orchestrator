from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from .io import copy_from_target, copy_to_target


SummaryRenderer = Callable[[Path], str]
ResolveJobFn = Callable[[argparse.Namespace], tuple[Path, dict[str, Any], dict[str, str]]]
CreateBundleFn = Callable[[dict[str, Any], dict[str, str]], Path]
CopyToTargetFn = Callable[[Path, str], None]
CopyFromTargetFn = Callable[[str, Path], None]
RunPostPullHooksFn = Callable[[dict[str, Any], dict[str, str]], list[str]]
RenderPullSummaryFn = Callable[[dict[str, Any], dict[str, str], Path], str]


class FormatDict(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"job config must be a mapping: {path}")
    return dict(payload)


def resolve_job_path(job: str, *, job_dir: Path) -> Path:
    candidate = Path(job).expanduser()
    if candidate.exists():
        return candidate.resolve()
    named = job_dir / f"{job}.yaml"
    if named.exists():
        return named.resolve()
    raise FileNotFoundError(f"unknown colab job: {job}")


def parse_sets(values: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in values or []:
        if "=" not in item:
            raise ValueError(f"invalid --set value: {item}")
        key, value = item.split("=", maxsplit=1)
        key = key.strip()
        if not key:
            raise ValueError(f"invalid --set key: {item}")
        out[key] = value
    return out


def render_value(value: Any, context: dict[str, str]) -> Any:
    if isinstance(value, str):
        return value.format_map(FormatDict(context))
    if isinstance(value, list):
        return [render_value(item, context) for item in value]
    if isinstance(value, dict):
        return {str(key): render_value(item, context) for key, item in value.items()}
    return value


def build_job_context(
    job_cfg: dict[str, Any],
    *,
    repo_root: Path,
    default_drive_root: str,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    overrides = dict(overrides or {})
    meta = dict(job_cfg.get("job", {}))
    bundle = dict(job_cfg.get("bundle", {}))
    colab = dict(job_cfg.get("colab", {}))
    run = dict(job_cfg.get("run", {}))
    pull = dict(job_cfg.get("pull", {}))

    context: dict[str, str] = {
        "job_name": str(meta.get("name", overrides.get("job_name", "colab_job"))),
        "repo_name": repo_root.name,
        "repo_root": str(repo_root),
        "drive_root": str(colab.get("drive_root", default_drive_root)),
        "checkout_dir": str(colab.get("checkout_dir", f"/content/{repo_root.name}")),
    }
    context["workdir"] = str(colab.get("workdir", context["checkout_dir"]))
    context["run_id"] = str(overrides.get("run_id", meta.get("run_id", context["job_name"])))
    if "source_run_id" in overrides or "source_run_id" in meta:
        context["source_run_id"] = str(overrides.get("source_run_id", meta.get("source_run_id", "")))

    if "stages" in run:
        stages_val = run.get("stages")
        if isinstance(stages_val, list):
            context["stages"] = ",".join(str(x) for x in stages_val)
        elif stages_val is not None:
            context["stages"] = str(stages_val)

    context.update({key: str(value) for key, value in overrides.items()})

    local_bundle = str(bundle.get("local_path", f"dist/colab/{context['job_name']}.tar.gz"))
    context["bundle_local_path"] = render_value(local_bundle, context)
    context.setdefault("bundle_name", Path(context["bundle_local_path"]).name)
    context["bundle_drive_path"] = str(
        render_value(
            bundle.get("drive_path", "{drive_root}/bundles/{bundle_name}"),
            context,
        )
    )
    context["upload_target"] = str(render_value(bundle.get("upload_target", ""), context))
    context["drive_run_dir"] = str(render_value(pull.get("drive_run_dir", ""), context))
    context["local_run_dir"] = str(render_value(pull.get("local_run_dir", ""), context))
    return context


def bundle_excludes(job_cfg: dict[str, Any], context: dict[str, str]) -> list[str]:
    raw = job_cfg.get("bundle", {}).get("excludes", [])
    if not isinstance(raw, list):
        raise ValueError("bundle.excludes must be a list")
    root_name = context["repo_name"]
    rendered = [render_value(item, context) for item in raw]
    return [f"--exclude={root_name}/{str(item).strip('/')}" for item in rendered if str(item).strip("/")]


def create_bundle(
    job_cfg: dict[str, Any],
    context: dict[str, str],
    *,
    repo_root: Path,
    subprocess_module=subprocess,
) -> Path:
    bundle_path = Path(context["bundle_local_path"]).expanduser()
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess_module.run(
        [
            "tar",
            "-czf",
            str(bundle_path),
            *bundle_excludes(job_cfg, context),
            "-C",
            str(repo_root.parent),
            context["repo_name"],
        ],
        check=True,
        env=dict(os.environ, LC_ALL="C"),
    )
    return bundle_path


def argv_to_notebook_line(argv: list[str]) -> str:
    return "!" + " ".join(shlex.quote(str(token)) for token in argv)


def render_sync_from_drive_lines(job_cfg: dict[str, Any], context: dict[str, str]) -> list[str]:
    sync_items = job_cfg.get("colab", {}).get("sync_from_drive", [])
    if not sync_items:
        return []
    if not isinstance(sync_items, list):
        raise ValueError("colab.sync_from_drive must be a list")

    lines: list[str] = []
    for item in sync_items:
        if not isinstance(item, dict):
            raise ValueError("each colab.sync_from_drive entry must be a mapping")
        drive_path = str(render_value(item.get("drive_path", ""), context)).strip()
        local_path = str(render_value(item.get("local_path", ""), context)).strip()
        if not drive_path or not local_path:
            raise ValueError("colab.sync_from_drive entries require drive_path and local_path")
        mode = str(item.get("mode", "file")).strip().lower()
        local_parent = shlex.quote(str(Path(local_path).parent))
        quoted_src = shlex.quote(drive_path)
        quoted_dst = shlex.quote(local_path)
        lines.append(f"!mkdir -p {local_parent}")
        if mode == "file":
            lines.append(f"!cp -f {quoted_src} {quoted_dst}")
        elif mode == "dir":
            quoted_dst_parent = shlex.quote(str(Path(local_path).parent))
            lines.append(
                "!if [ -d "
                f"{quoted_src} ]; then "
                "if command -v rsync >/dev/null 2>&1; "
                f"then rsync -a {quoted_src}/ {quoted_dst}/; "
                f"else rm -rf {quoted_dst} && mkdir -p {quoted_dst_parent} && cp -R {quoted_src} {quoted_dst}; fi; "
                "fi"
            )
        else:
            raise ValueError("colab.sync_from_drive mode must be 'file' or 'dir'")
    return lines


def render_sync_to_drive_lines(job_cfg: dict[str, Any], context: dict[str, str]) -> list[str]:
    sync_items = job_cfg.get("colab", {}).get("sync_to_drive", [])
    if not sync_items:
        return []
    if not isinstance(sync_items, list):
        raise ValueError("colab.sync_to_drive must be a list")

    lines: list[str] = []
    for item in sync_items:
        if not isinstance(item, dict):
            raise ValueError("each colab.sync_to_drive entry must be a mapping")
        drive_path = str(render_value(item.get("drive_path", ""), context)).strip()
        local_path = str(render_value(item.get("local_path", ""), context)).strip()
        if not drive_path or not local_path:
            raise ValueError("colab.sync_to_drive entries require drive_path and local_path")
        mode = str(item.get("mode", "file")).strip().lower()
        quoted_src = shlex.quote(local_path)
        quoted_dst = shlex.quote(drive_path)
        quoted_dst_parent = shlex.quote(str(Path(drive_path).parent))
        lines.append(f"!mkdir -p {quoted_dst_parent}")
        if mode == "dir":
            lines.append(
                "!if command -v rsync >/dev/null 2>&1; "
                f"then rsync -a --delete {quoted_src}/ {quoted_dst}/; "
                f"else rm -rf {quoted_dst} && mkdir -p {quoted_dst_parent} && cp -R {quoted_src} {quoted_dst}; fi"
            )
        elif mode == "file":
            lines.append(f"!cp -f {quoted_src} {quoted_dst}")
        else:
            raise ValueError("colab.sync_to_drive mode must be 'file' or 'dir'")
    return lines


def render_launcher(job_cfg: dict[str, Any], context: dict[str, str]) -> str:
    colab = dict(job_cfg.get("colab", {}))
    run = dict(job_cfg.get("run", {}))
    auth = bool(colab.get("auth", True))
    mount_drive = bool(colab.get("mount_drive", True))
    checkout_dir = Path(context["checkout_dir"])
    checkout_parent = str(checkout_dir.parent)

    lines: list[str] = ["# Cell 1"]
    if auth or mount_drive:
        imports: list[str] = []
        if auth:
            imports.append("auth")
        if mount_drive:
            imports.append("drive")
        lines.append(f"from google.colab import {', '.join(imports)}")
        if auth:
            lines.append("auth.authenticate_user()")
        if mount_drive:
            lines.append("drive.mount('/content/drive')")
    else:
        lines.append("# no auth or drive mount required for this job")

    lines.extend(
        [
            "",
            "# Cell 2",
            f"!rm -rf {context['checkout_dir']}",
            f"!tar -xzf \"{context['bundle_drive_path']}\" -C {checkout_parent}",
            f"%cd {context['workdir']}",
        ]
    )

    sync_lines = render_sync_from_drive_lines(job_cfg, context)
    if sync_lines:
        lines.extend(sync_lines)

    pre_run_lines = run.get("pre_run_lines", [])
    if pre_run_lines:
        if not isinstance(pre_run_lines, list):
            raise ValueError("run.pre_run_lines must be a list")
        lines.extend(str(render_value(item, context)) for item in pre_run_lines)

    lines.extend(["", "# Cell 3"])
    if "argv" in run:
        argv = render_value(run["argv"], context)
        if not isinstance(argv, list):
            raise ValueError("run.argv must be a list")
        lines.append(argv_to_notebook_line([str(item) for item in argv]))
    elif "shell" in run:
        shell_lines = render_value(run["shell"], context)
        if not isinstance(shell_lines, list):
            raise ValueError("run.shell must be a list")
        for item in shell_lines:
            text = str(item)
            if text.startswith(("!", "%")):
                lines.append(text)
            else:
                lines.append("!" + text)
    else:
        raise ValueError("job config must define run.argv or run.shell")

    post_run_lines = run.get("post_run_lines", [])
    if post_run_lines:
        if not isinstance(post_run_lines, list):
            raise ValueError("run.post_run_lines must be a list")
        lines.extend(["", "# Cell 4"])
        lines.extend(str(render_value(item, context)) for item in post_run_lines)
    else:
        sync_to_drive_lines = render_sync_to_drive_lines(job_cfg, context)
        if sync_to_drive_lines:
            lines.extend(["", "# Cell 4"])
            lines.extend(sync_to_drive_lines)

    lines.append("")
    return "\n".join(lines)


def summarize_generic(job_cfg: dict[str, Any], context: dict[str, str], run_dir: Path) -> str:
    pull = dict(job_cfg.get("pull", {}))
    summary_files = pull.get("summary_files", [])
    if not isinstance(summary_files, list):
        raise ValueError("pull.summary_files must be a list")
    log_globs = pull.get("log_globs", ["logs/*.log"])
    if not isinstance(log_globs, list):
        raise ValueError("pull.log_globs must be a list")

    lines = [f"run_dir: {run_dir}", f"job: {context['job_name']}", ""]
    if summary_files:
        lines.append("summary_files:")
        for rel in summary_files:
            rel_path = Path(str(render_value(rel, context)))
            full_path = run_dir / rel_path
            status = "present" if full_path.exists() else "missing"
            lines.append(f"- {rel_path}: {status}")
        lines.append("")

    log_candidates: list[Path] = []
    for pattern in log_globs:
        log_candidates.extend(sorted(run_dir.glob(str(render_value(pattern, context)))))
    if log_candidates:
        latest = sorted(log_candidates)[-1]
        try:
            tail = latest.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]
        except Exception:
            tail = []
        lines.append(f"latest_log: {latest.relative_to(run_dir)}")
        if tail:
            lines.extend(tail)
    else:
        lines.append("latest_log: -")
    return "\n".join(lines)


def render_pull_summary(
    job_cfg: dict[str, Any],
    context: dict[str, str],
    run_dir: Path,
    *,
    summary_renderers: Mapping[str, SummaryRenderer] | None = None,
) -> str:
    summary_kind = str(job_cfg.get("pull", {}).get("summary", "generic")).strip().lower()
    if summary_kind == "generic":
        return summarize_generic(job_cfg, context, run_dir)
    renderer = dict(summary_renderers or {}).get(summary_kind)
    if renderer is None:
        raise ValueError(f"unknown pull.summary renderer: {summary_kind}")
    return renderer(run_dir)


def format_post_pull_output(name: str, stdout: str) -> str:
    text = str(stdout).strip()
    title = f"[post_pull:{name}]"
    if not text:
        return title
    try:
        payload = json.loads(text)
    except Exception:
        return title + "\n" + text
    if not isinstance(payload, dict):
        return title + "\n" + text

    lines = [title]
    ordered_fields = [
        ("sleeve_id", "sleeve_id"),
        ("program_name", "program"),
        ("operating_status", "operating_status"),
        ("health_trend", "health_trend"),
        ("scorecard_status", "scorecard_status"),
        ("decision_status", "decision_status"),
        ("history_count", "history_count"),
        ("triggered_degrade_rule_count", "triggered_degrade_rules"),
        ("triggered_kill_rule_count", "triggered_kill_rules"),
        ("monitoring_run_at", "monitoring_run_at"),
    ]
    emitted = False
    for key, label in ordered_fields:
        if key in payload:
            lines.append(f"- {label}: {payload[key]}")
            emitted = True
    if emitted:
        return "\n".join(lines)
    return title + "\n" + text


def run_post_pull_hooks(
    job_cfg: dict[str, Any],
    context: dict[str, str],
    *,
    repo_root: Path,
    subprocess_module=subprocess,
) -> list[str]:
    hooks = job_cfg.get("pull", {}).get("post_pull", [])
    if not hooks:
        return []
    if not isinstance(hooks, list):
        raise ValueError("pull.post_pull must be a list")

    outputs: list[str] = []
    for idx, hook in enumerate(hooks):
        if not isinstance(hook, dict):
            raise ValueError("each pull.post_pull entry must be a mapping")
        name = str(hook.get("name", f"hook_{idx + 1}")).strip() or f"hook_{idx + 1}"
        cwd_raw = str(render_value(hook.get("cwd", str(repo_root)), context))
        cwd = Path(cwd_raw).expanduser()
        if not cwd.is_absolute():
            cwd = repo_root / cwd
        argv = render_value(hook.get("argv", []), context)
        if not isinstance(argv, list) or not argv:
            raise ValueError("pull.post_pull entries require non-empty argv")
        cmd = [str(token) for token in argv]
        proc = subprocess_module.run(
            cmd,
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=str(repo_root)),
        )
        stdout = proc.stdout.strip()
        outputs.append(format_post_pull_output(name, stdout))
    return outputs


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    show = sub.add_parser("show")
    show.add_argument("--job", required=True)
    show.add_argument("--set", dest="sets", action="append", default=None)

    bundle = sub.add_parser("bundle")
    bundle.add_argument("--job", required=True)
    bundle.add_argument("--set", dest="sets", action="append", default=None)
    bundle.add_argument("--bundle_path", default="")
    bundle.add_argument("--upload_target", default="")
    bundle.add_argument("--upload_root", default="")
    bundle.add_argument("--upload", action="store_true")
    bundle.add_argument("--print_launcher", action="store_true")

    push = sub.add_parser("push")
    push.add_argument("--job", required=True)
    push.add_argument("--set", dest="sets", action="append", default=None)
    push.add_argument("--bundle_path", default="")
    push.add_argument("--upload_target", default="")
    push.add_argument("--upload_root", default="")

    launcher = sub.add_parser("launcher")
    launcher.add_argument("--job", required=True)
    launcher.add_argument("--set", dest="sets", action="append", default=None)
    launcher.add_argument("--bundle_drive_path", default="")

    pull = sub.add_parser("pull")
    pull.add_argument("--job", required=True)
    pull.add_argument("--set", dest="sets", action="append", default=None)
    pull.add_argument("--drive_run_dir", default="")
    pull.add_argument("--local_run_dir", default="")

    return parser.parse_args(argv)


def resolve_job(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    job_dir: Path,
    default_drive_root: str,
) -> tuple[Path, dict[str, Any], dict[str, str]]:
    job_path = resolve_job_path(str(args.job), job_dir=job_dir)
    job_cfg = load_yaml(job_path)
    overrides = parse_sets(getattr(args, "sets", None))
    context = build_job_context(job_cfg, repo_root=repo_root, default_drive_root=default_drive_root, overrides=overrides)
    context["job_config_path"] = str(job_path)
    return job_path, job_cfg, context


def apply_bundle_overrides(args: argparse.Namespace, context: dict[str, str]) -> dict[str, str]:
    updated = dict(context)
    if getattr(args, "bundle_path", ""):
        updated["bundle_local_path"] = str(args.bundle_path)
        updated["bundle_name"] = Path(str(args.bundle_path)).name
    if getattr(args, "upload_target", ""):
        updated["upload_target"] = str(args.upload_target)
    elif getattr(args, "upload_root", ""):
        updated["upload_target"] = f"{str(args.upload_root).rstrip('/')}/bundles/{updated['bundle_name']}"
    if getattr(args, "bundle_drive_path", ""):
        updated["bundle_drive_path"] = str(args.bundle_drive_path)
    return updated


def cmd_show(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    job_dir: Path,
    default_drive_root: str,
    resolve_job_fn: ResolveJobFn | None = None,
) -> int:
    resolver = resolve_job_fn or (
        lambda namespace: resolve_job(
            namespace,
            repo_root=repo_root,
            job_dir=job_dir,
            default_drive_root=default_drive_root,
        )
    )
    job_path, job_cfg, context = resolver(args)
    rendered = render_value(job_cfg, context)
    payload = {
        "job_path": str(job_path),
        "context": context,
        "job": rendered,
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_bundle(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    job_dir: Path,
    default_drive_root: str,
    resolve_job_fn: ResolveJobFn | None = None,
    create_bundle_fn: CreateBundleFn | None = None,
    copy_to_target_fn: CopyToTargetFn = copy_to_target,
) -> int:
    resolver = resolve_job_fn or (
        lambda namespace: resolve_job(
            namespace,
            repo_root=repo_root,
            job_dir=job_dir,
            default_drive_root=default_drive_root,
        )
    )
    _, job_cfg, context = resolver(args)
    context = apply_bundle_overrides(args, context)
    builder = create_bundle_fn or (lambda cfg, ctx: create_bundle(cfg, ctx, repo_root=repo_root))
    bundle_path = builder(job_cfg, context)
    upload_target = str(context.get("upload_target", "")).strip()
    if upload_target and bool(args.upload):
        copy_to_target_fn(bundle_path, upload_target)

    print(f"job: {context['job_name']}")
    print(f"bundle_path: {bundle_path}")
    if upload_target and bool(args.upload):
        print(f"upload_target: {upload_target}")
    elif upload_target:
        print(f"expected_upload_target: {upload_target}")
    if args.print_launcher:
        print("")
        print(render_launcher(job_cfg, context))
    return 0


def cmd_push(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    job_dir: Path,
    default_drive_root: str,
    resolve_job_fn: ResolveJobFn | None = None,
    copy_to_target_fn: CopyToTargetFn = copy_to_target,
) -> int:
    resolver = resolve_job_fn or (
        lambda namespace: resolve_job(
            namespace,
            repo_root=repo_root,
            job_dir=job_dir,
            default_drive_root=default_drive_root,
        )
    )
    _, _, context = resolver(args)
    context = apply_bundle_overrides(args, context)
    bundle_path = Path(context["bundle_local_path"]).expanduser()
    if not bundle_path.exists():
        raise FileNotFoundError(f"bundle not found: {bundle_path}")
    upload_target = str(context.get("upload_target", "")).strip()
    if not upload_target:
        raise ValueError("push requires an upload target")
    copy_to_target_fn(bundle_path, upload_target)
    print(f"job: {context['job_name']}")
    print(f"bundle_path: {bundle_path}")
    print(f"upload_target: {upload_target}")
    return 0


def cmd_launcher(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    job_dir: Path,
    default_drive_root: str,
    resolve_job_fn: ResolveJobFn | None = None,
) -> int:
    resolver = resolve_job_fn or (
        lambda namespace: resolve_job(
            namespace,
            repo_root=repo_root,
            job_dir=job_dir,
            default_drive_root=default_drive_root,
        )
    )
    _, job_cfg, context = resolver(args)
    context = apply_bundle_overrides(args, context)
    print(render_launcher(job_cfg, context))
    return 0


def cmd_pull(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    job_dir: Path,
    default_drive_root: str,
    summary_renderers: Mapping[str, SummaryRenderer] | None = None,
    resolve_job_fn: ResolveJobFn | None = None,
    copy_from_target_fn: CopyFromTargetFn = copy_from_target,
    run_post_pull_hooks_fn: RunPostPullHooksFn | None = None,
    render_pull_summary_fn: RenderPullSummaryFn | None = None,
) -> int:
    resolver = resolve_job_fn or (
        lambda namespace: resolve_job(
            namespace,
            repo_root=repo_root,
            job_dir=job_dir,
            default_drive_root=default_drive_root,
        )
    )
    _, job_cfg, context = resolver(args)
    if args.drive_run_dir:
        context["drive_run_dir"] = str(args.drive_run_dir)
    if args.local_run_dir:
        context["local_run_dir"] = str(args.local_run_dir)

    drive_run_dir = context.get("drive_run_dir", "").strip()
    local_run_dir = context.get("local_run_dir", "").strip()
    if not drive_run_dir or not local_run_dir:
        raise ValueError("pull requires drive_run_dir and local_run_dir")

    local_path = Path(local_run_dir).expanduser()
    copy_from_target_fn(drive_run_dir, local_path)
    renderer = render_pull_summary_fn or (
        lambda cfg, ctx, run_dir: render_pull_summary(cfg, ctx, run_dir, summary_renderers=summary_renderers)
    )
    summary_text = renderer(job_cfg, context, local_path)
    hook_runner = run_post_pull_hooks_fn or (lambda cfg, ctx: run_post_pull_hooks(cfg, ctx, repo_root=repo_root))
    post_pull_outputs = hook_runner(job_cfg, context)
    print(summary_text)
    if post_pull_outputs:
        print("")
        print("\n\n".join(post_pull_outputs))
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_root: Path | None = None,
    job_dir: Path | None = None,
    default_drive_root: str = "/content/drive/MyDrive/project",
    summary_renderers: Mapping[str, SummaryRenderer] | None = None,
) -> None:
    root = (repo_root or Path.cwd()).resolve()
    resolved_job_dir = (job_dir or root / "configs" / "colab_jobs").resolve()
    args = parse_args(argv)
    if args.cmd == "show":
        raise SystemExit(
            cmd_show(
                args,
                repo_root=root,
                job_dir=resolved_job_dir,
                default_drive_root=default_drive_root,
            )
        )
    if args.cmd == "bundle":
        raise SystemExit(
            cmd_bundle(
                args,
                repo_root=root,
                job_dir=resolved_job_dir,
                default_drive_root=default_drive_root,
            )
        )
    if args.cmd == "push":
        raise SystemExit(
            cmd_push(
                args,
                repo_root=root,
                job_dir=resolved_job_dir,
                default_drive_root=default_drive_root,
            )
        )
    if args.cmd == "launcher":
        raise SystemExit(
            cmd_launcher(
                args,
                repo_root=root,
                job_dir=resolved_job_dir,
                default_drive_root=default_drive_root,
            )
        )
    if args.cmd == "pull":
        raise SystemExit(
            cmd_pull(
                args,
                repo_root=root,
                job_dir=resolved_job_dir,
                default_drive_root=default_drive_root,
                summary_renderers=summary_renderers,
            )
        )
    raise SystemExit(2)


if __name__ == "__main__":
    main()
