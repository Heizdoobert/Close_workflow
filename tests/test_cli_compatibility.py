"""Public output consumed by shell scripts and the Agent_system CLI bridge."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def flow_task(fake_redis, tmp_path, monkeypatch):
    monkeypatch.setenv("FLOW_HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")

    def invoke(*args):
        return subprocess.run(
            [sys.executable, "-m", "flow_engine", *args],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, encoding="utf-8", timeout=10,
        )

    return invoke


def test_script_can_poll_the_enqueued_id(flow_task, fake_redis, tmp_path):
    submitted = flow_task("enqueue", "kiểm tra", "--confirm")
    assert submitted.returncode == 0, submitted.stderr
    task_id = submitted.stdout.strip()
    assert task_id.isascii() and task_id.isdecimal()
    assert (tmp_path / "incoming_tasks" / f"{task_id}.txt").read_text(encoding="utf-8") == "kiểm tra"

    for state in ("queued", "done"):
        if state == "done":
            fake_redis.db[f"taskstate:{task_id}"] = {"status": "done", "result": "đã xong"}
        response = flow_task("status", task_id)
        assert response.returncode == 0, response.stderr
        # The existing bridge combines stdout and stderr before passing it to callers.
        record = json.loads(response.stdout + response.stderr)
        assert record["status"] == state
        assert record["result"] == ("đã xong" if state == "done" else "")

    fake_redis.db.clear()
    after_expiry = flow_task("status", task_id)
    assert after_expiry.returncode == 0
    assert json.loads(after_expiry.stdout) == record

    unknown = flow_task("status", "unrecognized-id")
    assert unknown.returncode == 0
    assert json.loads(unknown.stdout)["status"] == "unknown"


def test_script_can_poll_a_specific_plan_revision(flow_task, tmp_path):
    plan_id = "20261207-091500-abcd"
    folder = tmp_path / "plans" / plan_id
    folder.mkdir(parents=True)
    (folder / "plan.json").write_text("{}", encoding="utf-8")
    state = {"status": "done", "steps": {"s1": {"status": "done"}}, "cost_usd": 0.02}
    (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (folder / "report.md").write_text("OK", encoding="utf-8")

    response = flow_task("status", plan_id)
    assert response.returncode == 0, response.stderr
    record = json.loads(response.stdout + response.stderr)
    assert record["id"] == plan_id and record["status"] == "done"
    assert record["steps"] == {"s1": "done"}
    assert record["cost_usd"] == 0.02
    assert Path(record["report"]) == folder / "report.md"
