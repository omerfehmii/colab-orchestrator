from __future__ import annotations

from pathlib import Path

from colab_orchestrator.job import main as job_main


def render_custom_summary(run_dir: Path) -> str:
    return f"custom summary for {run_dir.name}"


if __name__ == "__main__":
    job_main(
        repo_root=Path.cwd(),
        job_dir=Path.cwd() / "configs" / "colab_jobs",
        default_drive_root="/content/drive/MyDrive/my-project",
        summary_renderers={
            "custom": render_custom_summary,
        },
    )
