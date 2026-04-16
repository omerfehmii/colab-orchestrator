from __future__ import annotations

from pathlib import Path

from colab_orchestrator import job


def test_build_job_context_is_repo_agnostic(tmp_path: Path) -> None:
    repo_root = tmp_path / "demo-research"
    repo_root.mkdir()
    job_cfg = {
        "job": {"name": "demo_job"},
        "bundle": {"local_path": "dist/{job_name}.tar.gz"},
        "pull": {
            "drive_run_dir": "gdrive:demo/runs/{run_id}",
            "local_run_dir": "runs/{run_id}",
        },
    }

    context = job.build_job_context(
        job_cfg,
        repo_root=repo_root,
        default_drive_root="/content/drive/MyDrive/demo-research",
        overrides={"run_id": "refresh_001"},
    )

    assert context["repo_name"] == "demo-research"
    assert context["repo_root"] == str(repo_root)
    assert context["bundle_local_path"] == "dist/demo_job.tar.gz"
    assert context["drive_run_dir"] == "gdrive:demo/runs/refresh_001"
    assert context["local_run_dir"] == "runs/refresh_001"


def test_render_pull_summary_requires_registered_renderer(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "demo_job"
    run_dir.mkdir(parents=True)

    try:
        job.render_pull_summary({"pull": {"summary": "custom"}}, {"job_name": "demo"}, run_dir)
    except ValueError as exc:
        assert "unknown pull.summary renderer: custom" in str(exc)
    else:
        raise AssertionError("expected unknown renderer to fail")


def test_render_pull_summary_uses_registered_renderer(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "demo_job"
    run_dir.mkdir(parents=True)

    text = job.render_pull_summary(
        {"pull": {"summary": "custom"}},
        {"job_name": "demo"},
        run_dir,
        summary_renderers={"custom": lambda path: f"custom:{path.name}"},
    )

    assert text == "custom:demo_job"
