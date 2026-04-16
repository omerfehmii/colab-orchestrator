from __future__ import annotations

import json

from colab_orchestrator import control


def test_read_json_reads_remote_payload(monkeypatch) -> None:
    def fake_check_output(cmd: list[str], text: bool, stderr=None) -> str:
        assert cmd == [
            "rclone",
            "--retries",
            "1",
            "--low-level-retries",
            "1",
            "cat",
            "gdrive:demo/runs/job/control/status.json",
        ]
        assert text is True
        return json.dumps({"watcher_state": "IDLE"})

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)

    payload = control.read_json("gdrive:demo/runs/job/control/status.json", subprocess_module=control.subprocess)

    assert payload == {"watcher_state": "IDLE"}
