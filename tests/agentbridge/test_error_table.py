"""B2-T8 part C: design v2 section 7 error table, one test per row (GAP-16).

Test-only over the committed behaviour: planschema, plan_submit, grants, cli.status and the
flowexec runner on ``tests/fakeflow.py`` / ``tests/planfix.py``. Every failure row asserts the
exact state or code of that row and, where the plan has one, that the dependant is NOT_RUN.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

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
from planfix import BRIEF, mkplan, pol

import flow_engine.agentbridge.plan_submit as ps
import flow_engine.agentbridge.planschema as planschema
from flow_engine.agentbridge.cli import status
from flow_engine.agentbridge.grants import GrantError
from flow_engine.agentbridge.ledger import events
from flow_engine.agentbridge.plan_submit import server_entry, submit_plan
from flow_engine.agentbridge.planschema import PlanError, sha256_hex
from flow_engine.flowexec.runner import (
    Config,
    RealSpawner,
    Run,
    Slots,
    poll_once,
    prepare_run,
    run_plan,
)
from flow_engine.flowexec.worker_sandbox import SandboxError

ROOT = Path(__file__).resolve().parents[2]


def go(cfg: Config, sha: str) -> Dict[str, str]:
    return run_plan(prepare_run(sha, cfg), cfg, Slots(cfg.caps))


def usage(mid: str, tokens: int) -> str:
    return json.dumps({"type": "assistant", "message": {"id": mid, "usage": {"input_tokens": tokens}}})


def quota_line(reset: float) -> str:
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": reset}})


def spawn(cfg: Config) -> FakeSpawner:
    assert isinstance(cfg.spawner, FakeSpawner)
    return cfg.spawner


def refusals(cfg: Config) -> List[Dict[str, Any]]:
    p = cfg.bridge / "reports" / "refusals.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def report_dir(cfg: Config, job: str) -> Path:
    return cfg.bridge / "reports" / "demo" / "jobs" / job


def workdir(cfg: Config, sha: str, sid: str) -> Path:
    return cfg.state / "work" / sha / sid


def st(cfg: Config, now: float = 0.0) -> str:
    return status(cfg.bridge, now or cfg.clock(), cfg.policy, expect_uid=os.getuid())


# ---- rows 1-5: before any worker -------------------------------------------------


def test_row_01_invalid_plan_rejected_nothing_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plans = tmp_path / "plans"
    plans.mkdir()
    policy = pol(tmp_path)
    monkeypatch.setattr(ps, "POLICY", policy)
    cases: List[Tuple[bytes, str]] = [
        (mkplan({"steps.0.id": "../x"}), "BAD_ID"),
        (mkplan({"repo": "Other"}), "BAD_REPO"),
        (mkplan({"steps.0.secrets": ["TOK"]}), "SECRETS_DISABLED"),
        (b"{not json", ""),
    ]
    for raw, code in cases:
        with pytest.raises(PlanError) as e:
            submit_plan(raw, plans, policy)
        assert not code or e.value.code == code
        # the MCP server path: the agent gets isError with the reason, still nothing written
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "plan_submit", "arguments": {"plan": raw.decode()}}}  # fmt: skip
        out = io.BytesIO()
        ps.serve(io.BytesIO(json.dumps(req).encode() + b"\n"), out, plans)
        res = json.loads(out.getvalue())["result"]
        assert res["isError"] is True and (not code or res["content"][0]["text"].startswith(code))
    assert os.listdir(plans) == []


def test_row_02_hash_mismatch_refused_logged_and_listed(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    p = cfg.bridge / "plans" / sha
    p.chmod(0o644)
    p.write_bytes(mkplan({"title": "evil"}))
    with pytest.raises(PlanError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "REFUSED_HASH_MISMATCH"
    assert poll_once(cfg, Slots(cfg.caps)) == []
    assert [(x["sha"], x["code"]) for x in refusals(cfg)] == [(sha, "REFUSED_HASH_MISMATCH")]
    assert f"{sha} REFUSED_HASH_MISMATCH" in st(cfg)
    assert not spawn(cfg).started and not (cfg.state / "consumed").exists()


def test_row_03_no_grant_pending_expired_grant_expired(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    (cfg.bridge / "grants" / sha).unlink()
    with pytest.raises(GrantError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "PENDING_APPROVAL"
    assert f"{sha} PENDING_APPROVAL" in st(cfg)
    assert poll_once(cfg, Slots(cfg.caps)) == [] and refusals(cfg) == []  # waits silently
    clk = FakeClock()
    cfg2, sha2 = approved(tmp_path / "x", clock=clk)
    clk.t += 86401
    with pytest.raises(GrantError) as e2:
        prepare_run(sha2, cfg2)
    assert e2.value.code == "EXPIRED"
    assert f"{sha2} EXPIRED" in st(cfg2)
    assert poll_once(cfg2, Slots(cfg2.caps)) == [] and [x["code"] for x in refusals(cfg2)] == ["EXPIRED"]
    for c in (cfg, cfg2):
        assert not spawn(c).started and not (c.state / "consumed").exists()


def test_row_04_grant_consumed_refused(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    assert poll_once(cfg, Slots(cfg.caps)) == [sha]
    with pytest.raises(GrantError) as e:
        prepare_run(sha, cfg)
    assert e.value.code == "REFUSED_GRANT_CONSUMED"
    assert poll_once(cfg, Slots(cfg.caps)) == []
    assert [j.job_id for j in spawn(cfg).started] == ["s1"]  # ran once, never again
    assert [x["type"] for x in events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")].count("decision") == 1


def test_row_05_flowexec_down_waits_and_agent_has_no_other_way(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path)
    # no runner pass: the plan stays granted, nothing runs, no runs/ dir
    assert f"{sha} GRANTED until" in st(cfg)
    assert not (cfg.state / "runs").exists() and not spawn(cfg).started
    assert not (cfg.state / "consumed").exists()
    # the agent's only tool is plan_submit
    out = io.BytesIO()
    ps.serve(io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'), out, cfg.bridge / "plans")
    assert [t["name"] for t in json.loads(out.getvalue())["result"]["tools"]] == ["plan_submit"]
    # b2_setup.sh's own merge of the agent-bridge entry into the B1 managed-mcp.json
    src = (ROOT / "deploy" / "b2" / "b2_setup.sh").read_text()
    m = re.search(r"MERGE_PY='(.*?)'\n", src, re.DOTALL)
    assert m is not None
    base, dst = tmp_path / "managed-mcp.json", tmp_path / "merged.json"
    base.write_text(json.dumps({"mcpServers": {}}))
    entry = json.dumps(server_entry(False))
    subprocess.run([sys.executable, "-I", "-c", m.group(1), str(base), entry, str(dst)], check=True)
    assert set(json.loads(dst.read_text())["mcpServers"]) == {"agent-bridge"}


# ---- rows 6-8: input and budget failures -----------------------------------------


def test_row_06_input_missing_symlink_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for kind in ("ok", "missing", "symlink", "mismatch"):
        t = tmp_path / kind
        rep = t / "bridge" / "reports"
        rep.mkdir(parents=True)
        # plans may only name files under REPORTS: point that at this test's reports dir
        monkeypatch.setattr(planschema, "REPORTS", str(rep) + "/")
        data = b"INPUT-BYTES\n"
        real = rep / "up" / "r1.md"
        real.parent.mkdir()
        real.write_bytes(data)
        path, sha = str(real), sha256_hex(data)
        if kind == "missing":
            path = str(rep / "up" / "gone.md")
        elif kind == "symlink":
            (rep / "up" / "link.md").symlink_to(real)
            path = str(rep / "up" / "link.md")
        elif kind == "mismatch":
            sha = sha256_hex(b"OTHER")
        steps = [step("a", inputs=[{"path": path, "sha256": sha}]), step("b", ["a"])]
        cfg, plan_sha = approved(t, {"steps": steps})
        res = go(cfg, plan_sha)
        if kind == "ok":  # control: the harness itself stages a good input
            assert res == {"a": "DONE", "b": "DONE"} and len(spawn(cfg).started[0].inputs) == 1
            continue
        assert res == {"a": "FAILED_INPUT_HASH", "b": "NOT_RUN"}, kind
        assert not spawn(cfg).started and agent_refs(cfg) == [], kind
        assert not (cfg.state / "runs" / plan_sha / "inputs" / "a").exists(), kind
        assert "FAILED_INPUT_HASH" in ledger_text(cfg) and "INPUT-BYTES" not in ledger_text(cfg), kind


def test_row_07_budget_tokens_wall_children_dependants_not_run(tmp_path: Path) -> None:
    def kids() -> Dict[str, FakeProc]:
        body = json.dumps({"brief": BRIEF, "tier": "haiku"})
        return {"a": worker(requests={1: body}, lines=[""] * 3), "a.1": worker(lines=[usage("m", 5000)])}

    clk = FakeClock()
    cases = {
        "tokens": (FakeSpawner({"a": worker(lines=[usage("m1", 5000), "never"])}), {}, FakeClock()),
        "wall": (FakeSpawner({"a": worker(lines=[lambda: clk.advance(100)])}), {"wall_time": 60}, clk),
        "child tokens": (FakeSpawner(kids()), {}, FakeClock()),
    }
    for name, (sp, kw, c) in cases.items():
        cfg, sha = approved(
            tmp_path / name.replace(" ", "_"),
            {"steps": [step("a", **kw), step("b", ["a"])]}, spawner=sp, clock=c,
        )  # fmt: skip
        assert go(cfg, sha) == {"a": "FAILED_BUDGET", "b": "NOT_RUN"}, name
        assert all(p.killed for p in sp.procs.values()) and "b" not in sp.procs, name  # trees killed
        assert agent_refs(cfg) == [] and not workdir(cfg, sha, "a").exists(), name
        assert "FAILED_BUDGET" in ledger_text(cfg), name
    # the child count is held at max_children by refusing the extra request: no extra worker
    body = json.dumps({"brief": BRIEF, "tier": "haiku"})
    sp = FakeSpawner({"a": worker(requests={1: body, 2: body})})
    cfg, sha = approved(tmp_path / "cap", {"steps": [step("a", max_children=1)]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}
    assert sorted(j.job_id for j in sp.started) == ["a", "a.1"]
    assert not (sp.started[0].ctl / "requests" / "2.json").exists()


def test_row_08_handover_at_150k_kill_at_165k_continuation_h1(tmp_path: Path) -> None:
    first = worker(lines=[usage("m1", 150_000), usage("m2", 165_000), "never"], ctl={"handover.md": "HAND OVER\n"})
    sp = FakeSpawner({"a": [first]})
    cfg, sha = approved(tmp_path, {"steps": [step("a", token_budget=10**7), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE", "b": "DONE"}
    j1, j2 = sp.started[0], sp.started[1]
    assert (j1.flag_dir / "handover_only").exists()  # flagged at 150k
    assert first.killed  # killed at 165k, the line after it never read
    assert (j2.job_id, j2.resume_of) == ("a.h1", "a") and not (j2.flag_dir / "handover_only").exists()
    assert j2.brief == BRIEF + "\n\n## Handover\n" + "HAND OVER\n"
    assert "handover" in [e["type"] for e in events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")]
    assert agent_refs(cfg) == ["refs/heads/agent/demo/a", "refs/heads/agent/demo/b"]
    # no handover and no checkpoint: FAILED_CONTEXT, nothing pushed, dependant not run
    sp2 = FakeSpawner({"a": [worker(lines=[usage("m1", 150_000), usage("m2", 165_000)])]})
    cfg2, sha2 = approved(tmp_path / "bare", {"steps": [step("a", token_budget=10**7), step("b", ["a"])]}, spawner=sp2)
    assert go(cfg2, sha2) == {"a": "FAILED_CONTEXT", "b": "NOT_RUN"}
    assert sp2.procs["a"].killed and list(sp2.procs) == ["a"] and agent_refs(cfg2) == []
    assert "FAILED_CONTEXT" in ledger_text(cfg2)


# ---- rows 9-12: waiting and resuming ---------------------------------------------


def test_row_09_parallel_cap_job_waits_queued(tmp_path: Path) -> None:
    seen: List[Dict[str, str]] = []
    holder: Dict[str, Run] = {}
    first = {"go": True}

    def hold() -> str:  # the first worker holds its slot until the other step shows QUEUED
        if first["go"]:
            first["go"] = False
            end = time.time() + 10
            while time.time() < end:
                live = dict(holder["run"].live)
                if "QUEUED" in live.values():
                    seen.append(live)
                    break
                time.sleep(0.005)
        return ""

    sp = FakeSpawner(lambda job: worker(lines=[hold]))
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b")]}, spawner=sp)
    cfg.caps["sonnet"] = 1
    run = holder.setdefault("run", prepare_run(sha, cfg))
    res: Dict[str, str] = {}
    t = threading.Thread(target=lambda: res.update(run_plan(run, cfg, Slots(cfg.caps))), daemon=True)
    t.start()
    t.join(30)
    assert not t.is_alive() and res == {"a": "DONE", "b": "DONE"}
    assert len(seen) == 1 and sorted(seen[0].values()) == ["QUEUED", "RUNNING"]
    assert len(sp.started) == 2  # the queued one started only after the slot was free


def test_row_10_quota_wait_pauses_clocks_and_resumes_to_done(tmp_path: Path) -> None:
    clk = FakeClock()
    holder: Dict[str, Run] = {}
    at_wait: List[Tuple[str, int]] = []
    q = worker(lines=[lambda: quota_line(clk.t + 900)], rc=1, ctl={"checkpoint.json": '{"k": 1}'})
    sp = FakeSpawner({"a": [q]})
    cfg, sha = approved(tmp_path, {"steps": [step("a", wall_time=600), step("b", ["a"])]}, spawner=sp, clock=clk)

    def sleep(s: float) -> None:
        at_wait.append((holder["run"].live["a"], len(sp.started)))  # nothing is spawned while waiting
        clk.sleep(s)

    cfg.sleep = sleep
    run = holder.setdefault("run", prepare_run(sha, cfg))
    # wall_time 600 < the 900 s wait: only a paused budget clock lets this end DONE
    assert run_plan(run, cfg, Slots(cfg.caps)) == {"a": "DONE", "b": "DONE"}
    assert at_wait == [("QUOTA_WAIT", 1)] and clk.sleeps == [900.0]
    assert [j.job_id for j in sp.started if j.job_id.startswith("a")] == ["a", "a.h1"]
    assert '{"k": 1}' in sp.started[1].brief
    types = [e["type"] for e in events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")]
    assert types.count("quota") == 1 and types.count("checkpoint") == 1
    assert agent_refs(cfg) == ["refs/heads/agent/demo/a", "refs/heads/agent/demo/b"]


def test_row_11_stale_worker_killed_and_resumed_from_checkpoint(tmp_path: Path) -> None:
    clk = FakeClock()
    first = worker(lines=[lambda: clk.advance(601)], ctl={"checkpoint.json": '{"done": 1}'})
    sp = FakeSpawner({"a": [first]})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp, clock=clk)
    assert go(cfg, sha) == {"a": "DONE", "b": "DONE"}
    assert first.killed
    assert [j.job_id for j in sp.started] == ["a", "a.h1", "b"]
    assert sp.started[1].resume_of == "a" and '{"done": 1}' in sp.started[1].brief
    evs = events(cfg.bridge / "reports" / "demo" / "ledger.jsonl")
    assert any(e["type"] == "job_failed" and e["text"].startswith("STALE") for e in evs)
    assert agent_refs(cfg) == ["refs/heads/agent/demo/a", "refs/heads/agent/demo/b"]


def test_row_12_ledger_corrupt_no_further_step(tmp_path: Path) -> None:
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]})
    run = prepare_run(sha, cfg)
    led = cfg.bridge / "reports" / "demo" / "ledger.jsonl"
    led.write_bytes(led.read_bytes().replace(b"decision", b"DECISION"))
    assert run_plan(run, cfg, Slots(cfg.caps)) == {"a": "LEDGER_CORRUPT", "b": "NOT_RUN"}
    assert not spawn(cfg).started and agent_refs(cfg) == []
    assert not workdir(cfg, sha, "a").exists()
    # tampered while a runs (an early line: appends only check the last): a is DONE, the
    # per-step verify in front of b is what stops it
    sp = FakeSpawner()
    cfg2, sha2 = approved(tmp_path / "mid", {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    led2 = cfg2.bridge / "reports" / "demo" / "ledger.jsonl"

    def tamper() -> str:
        first, rest = led2.read_bytes().split(b"\n", 1)
        led2.write_bytes(first.replace(b"decision", b"DECISION") + b"\n" + rest)
        return ""

    sp.script = {"a": worker(lines=[tamper])}
    assert go(cfg2, sha2) == {"a": "DONE", "b": "LEDGER_CORRUPT"}
    assert [j.job_id for j in sp.started] == ["a"]


# ---- rows 13-16: worker, sandbox, secret, cleanup --------------------------------


def test_row_13_nonzero_exit_fails_step_nothing_pushed_report_kept(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(report="partial\n", rc=3)})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_WORKER", "b": "NOT_RUN"}
    assert agent_refs(cfg) == []
    assert (report_dir(cfg, "a") / "report.md").read_text() == "partial\n"
    assert "FAILED_WORKER: exit 3" in ledger_text(cfg) and list(sp.procs) == ["a"]


def test_row_14_sandbox_failure_is_failed_sandbox_no_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class NoSandbox(FakeSpawner):
        calls = 0

        def start(self, job: Any) -> Any:
            NoSandbox.calls += 1
            raise SandboxError("bwrap unavailable")

    sp = NoSandbox()
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_SANDBOX", "b": "NOT_RUN"}
    assert NoSandbox.calls == 1 and not sp.started  # one attempt, no retry, no other spawner
    assert agent_refs(cfg) == [] and not workdir(cfg, sha, "a").exists()
    assert "FAILED_SANDBOX" in ledger_text(cfg)
    # the real spawner without bwrap: no process other than git is ever started
    spawned: List[str] = []
    real = subprocess.Popen

    class Rec(real):  # type: ignore[type-arg, misc]
        def __init__(self, args: Any, *a: Any, **k: Any) -> None:
            spawned.append(" ".join(map(str, args)) if isinstance(args, (list, tuple)) else str(args))
            super().__init__(args, *a, **k)

    cfg2, sha2 = approved(tmp_path / "real", {"steps": [step("a"), step("b", ["a"])]})
    cfg2.bwrap = "no-such-bwrap-binary"
    cfg2.spawner = RealSpawner(cfg2)
    monkeypatch.setattr(subprocess, "Popen", Rec)
    assert go(cfg2, sha2) == {"a": "FAILED_SANDBOX", "b": "NOT_RUN"}
    assert spawned and all(c.split()[0].endswith("git") for c in spawned)
    assert agent_refs(cfg2) == []


def test_row_15_missing_secret_fails_before_start_name_only(tmp_path: Path) -> None:
    sp = FakeSpawner()
    cfg, sha = approved(
        tmp_path, {"steps": [step("a", secrets=["A_SECRET"]), step("b", ["a"])]}, secrets_on=True, spawner=sp
    )
    (cfg.state / "secrets" / "step" / "B_SECRET").write_bytes(b"B-SECRET-VALUE-77")
    assert go(cfg, sha) == {"a": "FAILED_SECRET", "b": "NOT_RUN"}
    assert not sp.started and agent_refs(cfg) == []
    text = ledger_text(cfg)
    assert "FAILED_SECRET: missing A_SECRET" in text
    assert "B_SECRET" not in text and "B-SECRET-VALUE-77" not in text and TOKEN.decode() not in text


def test_row_16_workspace_deleted_after_push_and_after_failure(tmp_path: Path) -> None:
    sp = FakeSpawner({"b": worker(rc=3)})
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE", "b": "FAILED_WORKER"}
    assert agent_refs(cfg) == ["refs/heads/agent/demo/a"]  # pushed first ...
    for sid in "ab":
        assert not workdir(cfg, sha, sid).exists()  # ... and the workspace is gone either way
        assert (report_dir(cfg, sid) / "report.md").exists()  # reports are kept, workspaces are not


# ---- row 17: report holding a secret (GAP-16) ------------------------------------


def test_row_17_secret_leak(tmp_path: Path) -> None:
    value = "STEP-SECRET-VALUE-9"
    sp = FakeSpawner({"a": worker(report="found it: " + value + "\n")})
    cfg, sha = approved(
        tmp_path, {"steps": [step("a", secrets=["TOK"]), step("b", ["a"])]}, secrets_on=True, spawner=sp
    )
    (cfg.state / "secrets" / "step" / "TOK").write_bytes(value.encode())
    assert go(cfg, sha) == {"a": "FAILED_SECRET", "b": "NOT_RUN"}
    assert not report_dir(cfg, "a").exists()  # the file is not kept
    assert agent_refs(cfg) == [] and not workdir(cfg, sha, "a").exists() and list(sp.procs) == ["a"]
    text = ledger_text(cfg)
    assert "FAILED_SECRET: TOK" in text and value not in text
    assert all(value not in p.read_text() for p in (cfg.bridge / "reports").rglob("*") if p.is_file())
