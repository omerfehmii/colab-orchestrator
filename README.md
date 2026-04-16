# Colab Orchestrator

`colab-orchestrator` is a reusable batch-style Google Colab orchestration layer.

It handles the repeatable mechanics around:
- bundling a repo
- uploading that bundle
- generating Colab launcher cells
- pulling results back locally
- optionally sending simple Drive-backed control commands

The package is intentionally generic. It is meant to be reused across projects
without inheriting one repo's summaries, reports, or research logic.

## What it handles

- resolve a named Colab job file
- build a repo bundle locally
- push the bundle to Drive or another configured target
- print the launcher cells for Colab
- pull outputs back locally
- run optional post-pull hooks
- send and inspect simple remote control commands through Drive-backed JSON files

## What it does not own

This package does not own project-specific behavior such as:

- custom pull summaries
- custom post-pull monitoring scripts
- repo-specific default Drive roots
- research or reporting code

Those stay in the consumer repo and are passed in as adapters.

## Install

```bash
pip install .
```

For editable local development:

```bash
pip install -e .
```

## CLI usage

When used as a standalone package, run commands from the consumer repo root:

```bash
python -m colab_orchestrator.job show --job <job>
python -m colab_orchestrator.job bundle --job <job>
python -m colab_orchestrator.job push --job <job>
python -m colab_orchestrator.job launcher --job <job>
python -m colab_orchestrator.job pull --job <job>
```

Or install the console scripts:

```bash
colab-job show --job <job>
colab-control status --drive_run_dir <target>
```

## Job config location

By default, the package looks for job files under:

```bash
configs/colab_jobs/
```

That can be overridden by the consumer repo.

See `examples/template_job.yaml` for a minimal job definition.

## Consumer pattern

The intended pattern for a consumer repo is:

1. keep this package generic
2. add a thin wrapper script inside the repo
3. register any custom summary renderers there
4. keep the existing command surface stable for users

That makes extraction clean and keeps future repos from inheriting one project's private reporting logic.

See `examples/consumer_wrapper.py` for a thin wrapper pattern.

## Development

Run tests with:

```bash
pytest -q
```
