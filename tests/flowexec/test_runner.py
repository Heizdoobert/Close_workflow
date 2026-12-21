"""B2-T5 runner tests (spec 5.2, 5.3, 6.2-6.6; P6; GAP-16; F-14, F-18; S1-S9).

Workers are FakeProcs, so no root, bwrap, network or claude binary is needed. Staging
repos are real git repos under tmp_path. Nothing here writes to /tmp.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fakeflow import (
    TOKEN,
    FakeClock,
    FakeProc,
    FakeSpawner,
    agent_refs,
    approved,
    ledger_text,
    step,
    worker,
)
from planfix import BRIEF, mkplan

import flow_engine.flowexec.checkouts as checkouts
from flow_engine.agentbridge.grants import GrantError
from flow_engine.agentbridge.ledger import events, verify
from flow_engine.agentbridge.planschema import PlanError, sha256_hex
from flow_engine.flowexec import runner
from flow_engine.flowexec.runner import (
    QUOTA_PAUSE_MAX_S,
    QUOTA_RETRY_MAX,
    Config,
    RealProc,
    RealSpawner,
    Slots,
    check_plan,
    ensure_tmp,
    poll_once,
    prepare_run,
    run_plan,
)
from flow_engine.flowexec.worker_sandbox import SandboxError

R = "/var/lib/agent-bridge/reports/"
ROOT = Path(__file__).resolve().parents[2]


def go(cfg: Config, sha: str) -> Dict[str, str]:
    return run_plan(prepare_run(sha, cfg), cfg, Slots(cfg.caps))


def usage(mid: str, tokens: int) -> str:
    return json.dumps(
        {"type": "assistant", "message": {"id": mid, "usage": {"input_tokens": tokens}}}
    )


def quota_line(reset: float) -> str:
    return json.dumps(
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": reset}}
    )


def spawn(cfg: Config) -> FakeSpawner:
    assert isinstance(cfg.spawner, FakeSpawner)
    return cfg.spawner


def jobs_dir(cfg: Config, sha: str) -> Path:
    return cfg.state / "runs" / sha / "jobs"


def reports(cfg: Config) -> Path:
    return cfg.bridge / "reports" / "demo" / "jobs"


# ---- part2b: refusals and failures before any worker ----------------------------


@pytest.mark.parametrize(
    "patch,st,on",
    [
        ({"steps.0.inputs": [{"path": R + "x", "sha256": "a" * 64}]}, "FAILED_INPUT_HASH", False),
        ({"steps.0.secrets": ["TOK"]}, "FAILED_SECRET", True),
    ],
)
def test_fails_before_spawn(tmp_path: Path, patch: Dict[str, Any], st: str, on: bool) -> None:
    cfg, sha = approved(tmp_path, patch, on)
    assert go(cfg, sha)["s1"] == st and not spawn(cfg).started


def test_missing_secret_logs_name_only(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"steps.0.secrets": ["TOK"]}, True)
    go(cfg, sha)
    assert "TOK" in ledger_text(cfg) and "FAILED_SECRET" in ledger_text(cfg)


def test_missing_token_fails_closed(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    (cfg.state / "secrets" / "claude_token").unlink()
    assert go(cfg, sha)["s1"] == "FAILED_SECRET" and not spawn(cfg).started


def test_p6_tamper_after_grant(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    p = cfg.bridge / "plans" / sha
    p.chmod(0o644)
    p.write_bytes(mkplan({"title": "evil"}))
    with pytest.raises(PlanError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "REFUSED_HASH_MISMATCH"
    assert not (cfg.state / "consumed").exists() and not spawn(cfg).started


def test_secrets_disabled(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"steps.0.secrets": ["TOK"]}, False)
    with pytest.raises(PlanError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "SECRETS_DISABLED" and not spawn(cfg).started
    assert not (cfg.state / "consumed").exists()


def test_bad_repo_refused(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    (tmp_path / "pol" / "repos.list").write_text("Other\n")
    with pytest.raises(PlanError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "BAD_REPO"


def test_second_prepare_is_consumed(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    prepare_run(sha, cfg)
    with pytest.raises(GrantError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "REFUSED_GRANT_CONSUMED"


def test_no_grant_is_pending_and_writes_no_consumption(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    (cfg.bridge / "grants" / sha).unlink()
    with pytest.raises(GrantError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "PENDING_APPROVAL" and not (cfg.state / "consumed").exists()


def test_plan_id_with_another_sha_refused_before_consuming(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    prepare_run(sha, cfg)  # ledger for plan "demo" now anchors sha
    raw = mkplan({"title": "second", "base_commit": "b" * 40})
    sha2 = sha256_hex(raw)
    (cfg.bridge / "plans" / sha2).write_bytes(raw)
    from flow_engine.agentbridge.grants import write_grant

    write_grant(sha2, cfg.bridge / "grants", cfg.clock(), tty_ok=lambda: True)
    with pytest.raises(PlanError) as e:
        prepare_run(sha2, cfg)
    assert e.value.code == "REFUSED_PLAN_ID_USED"
    assert not (cfg.state / "consumed" / sha2).exists()


def test_check_plan_writes_nothing(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    plan = check_plan(sha, cfg.bridge, cfg.policy)
    assert plan.plan_id == "demo" and sorted(p.name for p in tmp_path.rglob("*")) == before


def test_prepare_copies_plan_and_writes_decision(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    run = prepare_run(sha, cfg)
    assert (cfg.state / "runs" / sha / "plan.json").read_bytes() == (cfg.bridge / "plans" / sha).read_bytes()
    evs = events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")
    assert [e["type"] for e in evs] == ["decision"] and run.plan.sha256 == sha
    assert (cfg.state / "consumed" / sha).exists()


def test_bad_sha_name_refused(tmp_path: Path) -> None:
    cfg, _ = approved(tmp_path)
    for bad in ("../x", "a" * 63, "A" * 64, ""):
        with pytest.raises(PlanError):
            prepare_run(bad, cfg)


# ---- slots ----------------------------------------------------------------------


def test_slots_refuse_third_opus() -> None:
    s = Slots({"opus": 2, "sonnet": 3, "haiku": 4})
    assert s.try_acquire("opus") and s.try_acquire("opus") and not s.try_acquire("opus")
    s.release("opus")
    assert s.try_acquire("opus") and not s.try_acquire("nosuchtier")


def test_caps_bound_concurrency(tmp_path: Path) -> None:
    now = {"n": 0, "max": 0}
    lock = threading.Lock()

    def enter(job: Any) -> None:
        with lock:
            now["n"] += 1
            now["max"] = max(now["max"], now["n"])

    def leave() -> str:
        with lock:
            now["n"] -= 1
        return ""

    def make(job: Any) -> FakeProc:
        p = worker(lines=[lambda: time.sleep(0.03) or "", leave])
        inner = p.on_start
        assert inner is not None

        def start(j: Any) -> None:
            enter(j)
            inner(j)

        p.on_start = start
        return p

    cfg, sha = approved(tmp_path, {"steps": [step(x) for x in "abc"]}, spawner=FakeSpawner(make))
    cfg.caps["sonnet"] = 1
    assert go(cfg, sha) == {"a": "DONE", "b": "DONE", "c": "DONE"}
    assert now["max"] == 1


# ---- happy path, branches, failures ---------------------------------------------


def test_two_parallel_steps_done_with_branches(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b"), step("c", ["a", "b"])]})
    assert go(cfg, sha) == {"a": "DONE", "b": "DONE", "c": "DONE"}
    assert sorted(agent_refs(cfg)) == [
        "refs/heads/agent/demo/a", "refs/heads/agent/demo/b", "refs/heads/agent/demo/c",
    ]  # fmt: skip
    assert not (cfg.state / "work" / sha / "a").exists()  # workspace deleted
    led = cfg.bridge / "reports" / "demo" / "ledger.jsonl"
    assert verify(led, sha) >= 7
    types = [e["type"] for e in events(led)]
    assert types[0] == "decision" and "job_start" in types and types.count("job_done") == 3
    assert types[-1] == "close"
    for n in "abc":
        assert (reports(cfg) / n / "report.md").read_text() == "all good\n"


def test_job_gets_its_own_dirs_and_brief(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    go(cfg, sha)
    (j,) = spawn(cfg).started
    assert j.job_id == "s1" and j.depth == 0 and j.tier == "sonnet" and j.resume_of is None
    assert j.brief == BRIEF and (j.ctl.parent / "brief.md").read_text() == BRIEF
    assert j.ctl == jobs_dir(cfg, sha) / "s1" / "ctl" and j.flag_dir == j.ctl.parent / "flag"
    assert sorted(os.listdir(j.ctl)) == ["children", "report.md", "requests"]
    assert j.workspace == cfg.state / "work" / sha / "s1"
    assert TOKEN.decode() not in repr(j)


def test_over_budget_kills_and_skips_dependants(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(lines=[usage("m1", 5000), "never"])})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_BUDGET", "b": "NOT_RUN"}
    assert sp.procs["a"].killed and list(sp.procs) == ["a"]
    assert agent_refs(cfg) == []
    assert not (cfg.state / "work" / sha / "a").exists()


def test_f14_token_in_report(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(report="oops " + TOKEN.decode() + "\n")})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_SECRET", "b": "NOT_RUN"}
    assert not (reports(cfg) / "a" / "report.md").exists()
    assert agent_refs(cfg) == []
    assert TOKEN.decode() not in ledger_text(cfg) and "claude_token" in ledger_text(cfg)


def test_nonzero_exit_keeps_report(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(report="partial\n", rc=3)})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_WORKER", "b": "NOT_RUN"}
    assert (reports(cfg) / "a" / "report.md").read_text() == "partial\n"
    assert agent_refs(cfg) == [] and not (cfg.state / "work" / sha / "a").exists()


def test_sandbox_error_is_failed_sandbox(tmp_path: Path) -> None:
    def boom(job: Any) -> FakeProc:
        raise SandboxError("no bwrap")

    cfg, sha = approved(tmp_path, spawner=FakeSpawner(boom))
    assert go(cfg, sha)["s1"] == "FAILED_SANDBOX"
    assert not (cfg.state / "work" / sha / "s1").exists()


def test_corrupt_ledger_stops_the_plan(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b")]})
    run = prepare_run(sha, cfg)
    led = cfg.bridge / "reports" / "demo" / "ledger.jsonl"
    led.write_bytes(led.read_bytes().replace(b"decision", b"DECISION"))
    res = run_plan(run, cfg, Slots(cfg.caps))
    assert set(res.values()) <= {"LEDGER_CORRUPT", "NOT_RUN"} and "LEDGER_CORRUPT" in res.values()
    assert not spawn(cfg).started


@pytest.mark.parametrize("model", ["opus", "haiku"])
def test_tier_is_never_downgraded(tmp_path: Path, model: str) -> None:
    cfg, sha = approved(tmp_path, {"steps": [step("a", model=model)]})
    go(cfg, sha)
    assert spawn(cfg).started[0].tier == model


# ---- S1: scan the pushed commit -------------------------------------------------


def test_s1_secret_in_pushed_file(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(files={"leak.txt": "key=STEP-SECRET-VALUE-9\n"})})
    cfg, sha = approved(tmp_path, {"steps": [step("a", secrets=["TOK"])]}, True, spawner=sp)
    (cfg.state / "secrets" / "step" / "TOK").write_bytes(b"STEP-SECRET-VALUE-9")
    assert go(cfg, sha) == {"a": "FAILED_SECRET"}
    assert agent_refs(cfg) == [] and not (cfg.state / "work" / sha / "a").exists()
    text = ledger_text(cfg)
    assert "TOK" in text and "STEP-SECRET-VALUE-9" not in text


def test_s1_scan_error_is_failed_worker_and_pushes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise OSError("cat-file died")

    monkeypatch.setattr(checkouts, "scan_push", boom)
    cfg, sha = approved(tmp_path)
    assert go(cfg, sha)["s1"] == "FAILED_WORKER" and agent_refs(cfg) == []


def test_push_branch_callers_pass_secrets() -> None:
    src = (ROOT / "flow_engine" / "flowexec" / "runner.py").read_text()
    calls = re.findall(r"push_branch\((.*?)\n\s*\)\n", src, re.DOTALL)
    assert calls and all("secrets=" in c and "base=" in c for c in calls)
    assert "sensitive_paths" not in src  # S3


# ---- S2: no /tmp ----------------------------------------------------------------


def test_ensure_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", "elsewhere")
    p = ensure_tmp(tmp_path / "state")
    assert p == tmp_path / "state" / "tmp" and (p.stat().st_mode & 0o777) == 0o700
    assert os.environ["TMPDIR"] == str(p) and tempfile.tempdir == str(p)
    p.chmod(0o755)
    assert ensure_tmp(tmp_path / "state") == p and (p.stat().st_mode & 0o777) == 0o700


def test_ensure_tmp_refuses_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", "keep")
    (tmp_path / "state").mkdir()
    (tmp_path / "real").mkdir()
    (tmp_path / "state" / "tmp").symlink_to(tmp_path / "real")
    with pytest.raises(RuntimeError):
        ensure_tmp(tmp_path / "state")
    assert os.environ["TMPDIR"] == "keep" and tempfile.tempdir is None


def test_no_literal_tmp_in_flowexec_modules() -> None:
    for name in ("runner", "children", "checkouts", "secretscan", "inputs", "budget"):
        src = (ROOT / "flow_engine" / "flowexec" / (name + ".py")).read_text()
        assert "/tmp" not in src, name


def test_run_plan_never_uses_default_tempfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]})
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "does-not-exist"))
    assert go(cfg, sha) == {"a": "DONE", "b": "DONE"}


# ---- S4: quota cap --------------------------------------------------------------


def _quota_proc(clk: FakeClock, after: float) -> FakeProc:
    return worker(lines=[lambda: quota_line(clk.t + after)], rc=1, ctl={"checkpoint.json": "{}"})


def test_quota_four_exits_cap_after_three_sleeps(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": [_quota_proc(clk, 100) for _ in range(4)]})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp, clock=clk)
    assert QUOTA_RETRY_MAX == 3
    assert go(cfg, sha) == {"a": "FAILED_QUOTA_CAP", "b": "NOT_RUN"}
    assert clk.sleeps == [100.0, 100.0, 100.0]
    assert "QUOTA_CAP" in ledger_text(cfg) and agent_refs(cfg) == []
    assert [e["type"] for e in events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")].count("quota") == 3


def test_quota_forged_far_reset_never_sleeps(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": [_quota_proc(clk, 8 * 86400)]})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp, clock=clk)
    assert go(cfg, sha) == {"a": "FAILED_QUOTA_CAP"} and clk.sleeps == []


def test_quota_total_pause_is_capped(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": [_quota_proc(clk, 10800) for _ in range(4)]})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp, clock=clk)
    assert go(cfg, sha) == {"a": "FAILED_QUOTA_CAP"}
    assert clk.sleeps == [10800.0, 10800.0] and sum(clk.sleeps) <= QUOTA_PAUSE_MAX_S


def test_quota_twice_then_done_excludes_pause_from_wall_time(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": [_quota_proc(clk, 900), _quota_proc(clk, 900)]})
    cfg, sha = approved(
        tmp_path, {"steps": [step("a", wall_time=600)]}, spawner=sp, clock=clk
    )
    assert go(cfg, sha) == {"a": "DONE"}
    assert clk.sleeps == [900.0, 900.0]
    assert [j.job_id for j in sp.started] == ["a", "a.h1", "a.h2"]
    assert sp.started[1].resume_of == "a" and "checkpoint" in sp.started[1].brief.lower()
    assert sp.started[1].tier == "sonnet"
    types = [e["type"] for e in events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")]
    assert types.count("quota") == 2 and types.count("checkpoint") == 2


def test_quota_not_triggered_by_clean_exit_with_old_marker(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": worker(lines=[quota_line(clk.t + 50)], rc=0)})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp, clock=clk)
    assert go(cfg, sha) == {"a": "DONE"} and clk.sleeps == []


# ---- S5: handover, stale, flag --------------------------------------------------


def test_context_cut_continues_with_handover(tmp_path: Path) -> None:
    sp = FakeSpawner(
        {"a": [worker(lines=[usage("m1", 150_000)], ctl={"handover.md": "HAND OVER\n"})]}
    )
    cfg, sha = approved(tmp_path, {"steps": [step("a", token_budget=10**7)]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}
    first, second = sp.started
    assert (first.flag_dir / "handover_only").exists()
    assert second.job_id == "a.h1" and second.resume_of == "a" and second.workspace == first.workspace
    assert second.brief == BRIEF + "\n\n## Handover\n" + "HAND OVER\n"
    assert not (second.flag_dir / "handover_only").exists()
    assert "handover" in [e["type"] for e in events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")]
    assert agent_refs(cfg) == ["refs/heads/agent/demo/a"]


def test_context_cut_script_handover_is_used_as_is(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": [worker(lines=[usage("m1", 150_000)], ctl={"checkpoint.json": '{"k": 1}'})]})
    cfg, sha = approved(tmp_path, {"steps": [step("a", token_budget=10**7)]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}
    b = sp.started[1].brief
    assert b.startswith("generated: script") and BRIEF in b and '{"k": 1}' in b
    assert b.count("## Handover") == 0


def test_context_cut_without_handover_fails(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": [worker(lines=[usage("m1", 170_000)])]})
    cfg, sha = approved(tmp_path, {"steps": [step("a", token_budget=10**7), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_CONTEXT", "b": "NOT_RUN"}
    assert sp.procs["a"].killed and agent_refs(cfg) == []


def test_stale_worker_is_killed_and_resumed(tmp_path: Path) -> None:
    clk = FakeClock()
    first = worker(lines=[lambda: clk.advance(601)], ctl={"checkpoint.json": '{"done": 1}'})
    sp = FakeSpawner({"a": [first]})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp, clock=clk)
    assert go(cfg, sha) == {"a": "DONE"}
    assert first.killed
    assert [j.job_id for j in sp.started] == ["a", "a.h1"]
    assert '{"done": 1}' in sp.started[1].brief and "STALE" in ledger_text(cfg)


def test_continuation_never_inherits_a_stale_flag(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": [worker(lines=[lambda: clk.advance(601)])]})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp, clock=clk)
    planted = jobs_dir(cfg, sha) / "a.h1" / "flag"
    planted.mkdir(parents=True)
    (planted / "handover_only").write_text("")
    seen: List[bool] = []
    inner = spawn(cfg)._pick

    def pick(job: Any) -> FakeProc:
        seen.append((job.flag_dir / "handover_only").exists())
        return inner(job)

    spawn(cfg)._pick = pick  # type: ignore[method-assign]
    assert go(cfg, sha) == {"a": "DONE"} and seen == [False, False]


# ---- S6: budget delta -----------------------------------------------------------


def test_budget_is_charged_with_the_delta_not_the_running_total(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(lines=[usage("m1", 600), usage("m1", 700)])})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}  # 700 once, not 600 + 700


def test_budget_sums_across_messages(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(lines=[usage("m1", 600), usage("m2", 600)])})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_BUDGET"}


def test_wall_time_kills(tmp_path: Path) -> None:
    clk = FakeClock()
    sp = FakeSpawner({"a": worker(lines=[lambda: clk.advance(100)])})
    cfg, sha = approved(tmp_path, {"steps": [step("a", wall_time=60)]}, spawner=sp, clock=clk)
    assert go(cfg, sha) == {"a": "FAILED_BUDGET"} and sp.procs["a"].killed


# ---- S7: report copy per job ----------------------------------------------------


def test_report_copy_oserror_leaves_no_job_dir(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(ctl={"manifest.json": "x" * (1024 * 1024 + 1)})})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_WORKER"}
    assert not (reports(cfg) / "a").exists() and agent_refs(cfg) == []


def test_preexisting_report_job_dir_is_failed_worker(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"steps": [step("a")]})
    (reports(cfg) / "a").mkdir(parents=True)
    (reports(cfg) / "a" / "keep").write_text("mine")
    assert go(cfg, sha) == {"a": "FAILED_WORKER"}
    assert (reports(cfg) / "a" / "keep").read_text() == "mine"
    assert not (reports(cfg) / "a" / "report.md").exists() and agent_refs(cfg) == []


# ---- S8: main -------------------------------------------------------------------


def test_main_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    order: List[str] = []
    real_tmp = runner.ensure_tmp

    def tmp(state: Path) -> Path:
        order.append("tmp")
        return real_tmp(state)

    def poll(cfg: Config, slots: Slots) -> List[str]:
        order.append("poll")
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "STATE", tmp_path / "state")
    monkeypatch.setattr(runner, "BRIDGE", tmp_path / "bridge")
    monkeypatch.setattr(runner, "ensure_tmp", tmp)
    monkeypatch.setattr(runner, "probe", lambda bwrap="bwrap": order.append("probe"))
    monkeypatch.setattr(runner, "refresh_all", lambda bridge: order.append("refresh") or [])
    monkeypatch.setattr(runner, "poll_once", poll)
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", "restore-me")
    with caplog.at_level("INFO", logger="flowexec"):
        assert runner.main() == 0
    assert order == ["tmp", "probe", "refresh", "poll"]
    assert "sandbox ok" in caplog.text


# ---- S9: refusals ---------------------------------------------------------------


def _refusals(cfg: Config) -> List[Dict[str, Any]]:
    p = cfg.bridge / "reports" / "refusals.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_poll_once_runs_an_approved_plan(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    assert poll_once(cfg, Slots(cfg.caps)) == [sha]
    assert agent_refs(cfg) == ["refs/heads/agent/demo/s1"]
    assert poll_once(cfg, Slots(cfg.caps)) == [] and _refusals(cfg) == []


def test_poll_once_pending_plan_is_silent_and_untouched(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    (cfg.bridge / "grants" / sha).unlink()
    assert poll_once(cfg, Slots(cfg.caps)) == []
    assert _refusals(cfg) == [] and not (cfg.state / "runs").exists()
    assert not (cfg.state / "consumed").exists()


def test_poll_once_logs_refusal_once_without_detail(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"title": "SECRET-TITLE-DETAIL"})
    (tmp_path / "pol" / "repos.list").write_text("Other\n")
    assert poll_once(cfg, Slots(cfg.caps)) == []
    assert poll_once(cfg, Slots(cfg.caps)) == []  # not retried: no second line
    (line,) = _refusals(cfg)
    assert set(line) == {"ts", "sha", "code"} and line["sha"] == sha and line["code"] == "BAD_REPO"
    assert isinstance(line["ts"], float)
    p = cfg.bridge / "reports" / "refusals.jsonl"
    assert (p.stat().st_mode & 0o777) == 0o644 and "SECRET-TITLE" not in p.read_text()


def test_poll_once_hash_mismatch_is_logged(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    p = cfg.bridge / "plans" / sha
    p.chmod(0o644)
    p.write_bytes(mkplan({"title": "evil"}))
    assert poll_once(cfg, Slots(cfg.caps)) == []
    assert [x["code"] for x in _refusals(cfg)] == ["REFUSED_HASH_MISMATCH"]
    assert not spawn(cfg).started


def test_poll_once_expired_grant_is_logged_once_and_retried(tmp_path: Path) -> None:
    clk = FakeClock()
    cfg, sha = approved(tmp_path, clock=clk)
    clk.t += 86401
    assert poll_once(cfg, Slots(cfg.caps)) == [] and poll_once(cfg, Slots(cfg.caps)) == []
    assert [x["code"] for x in _refusals(cfg)] == ["EXPIRED"]
    from flow_engine.agentbridge.grants import write_grant

    (cfg.bridge / "grants" / sha).unlink()
    write_grant(sha, cfg.bridge / "grants", clk.t, tty_ok=lambda: True)
    assert poll_once(cfg, Slots(cfg.caps)) == [sha]


# ---- real process wrapper -------------------------------------------------------


def _popen(script: str) -> "subprocess.Popen[bytes]":
    return subprocess.Popen(
        ["/bin/sh", "-c", script], stdout=subprocess.PIPE, start_new_session=True
    )


def test_realproc_lines_and_exit() -> None:
    rp = RealProc(_popen("echo a; echo b"))
    assert list(rp.lines()) == ["a", "b"] and rp.poll() == 0


def test_realproc_yields_silence_and_kills_the_group() -> None:
    rp = RealProc(_popen("sleep 30 & wait"))
    got: List[str] = []
    for line in rp.lines():
        got.append(line)
        rp.kill()
    assert got and got[0] == "" and rp.poll() == -9


def test_real_spawner_fails_closed_without_bwrap(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    cfg.bwrap = "no-such-bwrap-binary"
    cfg.spawner = RealSpawner(cfg)
    assert go(cfg, sha)["s1"] == "FAILED_SANDBOX"
