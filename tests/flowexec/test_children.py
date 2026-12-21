"""B2-T5 children tests (spec 6.3, P20): requests, acceptance, delivery, step integration."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Dict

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
from planfix import BRIEF

from flow_engine.agentbridge.planschema import Step
from flow_engine.flowexec.children import (
    ChildRefused,
    ChildRequest,
    accept_child,
    ctl_dirs,
    deliver_report,
    remove_request,
    scan_requests,
)
from flow_engine.flowexec.runner import Slots, prepare_run, run_plan


def mkstep(model: str = "sonnet", max_children: int = 2) -> Step:
    return Step("a", BRIEF, model, 1000, 60, max_children, (), (), (), "agent/demo/a")


def req(n: int = 1, tier: str = "haiku", brief: str = BRIEF) -> ChildRequest:
    return ChildRequest(n, brief, tier)


def body(tier: str = "haiku", brief: str = BRIEF) -> str:
    return json.dumps({"brief": brief, "tier": tier})


# ---- accept_child ---------------------------------------------------------------


def test_accept_ok() -> None:
    accept_child(req(tier="haiku"), mkstep("sonnet"), 0, 1)
    accept_child(req(tier="sonnet"), mkstep("sonnet"), 1, 1)
    accept_child(req(tier="haiku"), mkstep("opus"), 0, 1)


@pytest.mark.parametrize(
    "r,model,used,left,code",
    [
        (req(tier="sonnet"), "haiku", 0, 5, "TIER_ABOVE_STEP"),
        (req(tier="opus"), "opus", 0, 5, "BAD_TIER"),
        (req(tier=""), "opus", 0, 5, "BAD_TIER"),
        (req(), "sonnet", 2, 5, "MAX_CHILDREN"),
        (req(), "sonnet", 0, 0, "NO_TOKENS"),
        (req(brief="no job here"), "sonnet", 0, 5, "BAD_BRIEF"),
        (req(brief=BRIEF + "\nJOB: second"), "sonnet", 0, 5, "BAD_BRIEF"),
    ],
)
def test_accept_refusals(r: ChildRequest, model: str, used: int, left: int, code: str) -> None:
    with pytest.raises(ChildRefused) as e:
        accept_child(r, mkstep(model), used, left)
    assert e.value.code == code


# ---- scan_requests / ctl_dirs ---------------------------------------------------


def test_p20_children_have_no_request_channel(tmp_path: Path) -> None:
    assert ctl_dirs(1) == [] and ctl_dirs(0) == ["children", "requests"]
    assert scan_requests(Path("/none"), 1) == []
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "1.json").write_text(body())
    assert scan_requests(tmp_path, 1) == []
    assert scan_requests(tmp_path / "missing", 0) == []


def test_scan_requests_shapes(tmp_path: Path) -> None:
    d = tmp_path / "requests"
    d.mkdir()
    (d / "2.json").write_text(body("sonnet"))
    (d / "1.json").write_text(body())
    for name in ("x.json", "01.json", "1.txt", "-3.json", "\u00b2.json"):
        (d / name).write_text(body())
    (d / "3.json").write_text("{not json")
    (d / "4.json").write_text(json.dumps({"brief": BRIEF, "tier": "haiku", "extra": 1}))
    (d / "5.json").write_text("x" * (64 * 1024 + 1))
    os.mkfifo(d / "6.json")
    (tmp_path / "real").write_text(body())
    (d / "7.json").symlink_to(tmp_path / "real")
    got = scan_requests(tmp_path, 0)
    assert [r.n for r in got] == [1, 2, 3, 4, 5, 6, 7]
    assert got[0] == ChildRequest(1, BRIEF, "haiku") and got[1].tier == "sonnet"
    for r in got[2:]:  # unusable files surface as empty requests, so accept_child refuses them
        assert (r.brief, r.tier) == ("", "")
        with pytest.raises(ChildRefused):
            accept_child(r, mkstep(), 0, 5)


def test_scan_requests_symlinked_dir_ignored(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "1.json").write_text(body())
    (tmp_path / "ctl").mkdir()
    (tmp_path / "ctl" / "requests").symlink_to(real)
    assert scan_requests(tmp_path / "ctl", 0) == []


def test_remove_request(tmp_path: Path) -> None:
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "1.json").write_text(body())
    remove_request(tmp_path, 1)
    remove_request(tmp_path, 1)  # already gone is fine
    assert not (tmp_path / "requests" / "1.json").exists()


# ---- deliver_report -------------------------------------------------------------


def test_deliver_report(tmp_path: Path) -> None:
    ctl, src = tmp_path / "ctl", tmp_path / "src"
    (ctl / "children").mkdir(parents=True)
    src.mkdir()
    (src / "report.md").write_text("R")
    deliver_report(ctl, 1, src, ["report.md"])
    assert (ctl / "children" / "1" / "report.md").read_text() == "R"
    with pytest.raises(OSError):  # a second delivery never overwrites
        deliver_report(ctl, 1, src, ["report.md"])


def test_deliver_report_never_follows_links(tmp_path: Path) -> None:
    ctl, src, out = tmp_path / "ctl", tmp_path / "src", tmp_path / "out"
    ctl.mkdir()
    src.mkdir()
    out.mkdir()
    (src / "report.md").write_text("R")
    (ctl / "children").symlink_to(out)
    with pytest.raises(OSError):
        deliver_report(ctl, 1, src, ["report.md"])
    assert list(out.iterdir()) == []
    (ctl / "children").unlink()
    (ctl / "children").mkdir()
    (ctl / "children" / "2").symlink_to(out)
    with pytest.raises(OSError):
        deliver_report(ctl, 2, src, ["report.md"])
    assert list(out.iterdir()) == []


# ---- children inside a step -----------------------------------------------------


def go(cfg, sha):  # type: ignore[no-untyped-def]
    return run_plan(prepare_run(sha, cfg), cfg, Slots(cfg.caps))


def test_child_flow(tmp_path: Path) -> None:
    sp = FakeSpawner(
        {
            "a": worker(requests={1: body()}),
            "a.1": worker(report="CHILD REPORT\n"),
        }
    )
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}
    jobs = {j.job_id: j for j in sp.started}
    assert sorted(jobs) == ["a", "a.1"]
    parent, child = jobs["a"], jobs["a.1"]
    assert child.depth == 1 and parent.depth == 0 and child.tier == "haiku"
    assert child.workspace != parent.workspace
    assert not (child.ctl / "requests").exists() and not (child.ctl / "children").exists()
    assert (parent.ctl / "children" / "1" / "report.md").read_text() == "CHILD REPORT\n"
    reports = cfg.bridge / "reports" / "demo" / "jobs"
    assert (reports / "a.1" / "report.md").read_text() == "CHILD REPORT\n"
    assert (reports / "a" / "report.md").exists()
    assert not (parent.ctl / "requests" / "1.json").exists()
    assert agent_refs(cfg) == ["refs/heads/agent/demo/a"]  # child workspaces are never pushed
    assert not child.workspace.exists()


def test_child_beyond_max_children_refused(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(requests={1: body(), 2: body()})})
    cfg, sha = approved(tmp_path, {"steps": [step("a", max_children=1)]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}
    assert sorted(j.job_id for j in sp.started) == ["a", "a.1"]
    assert not (sp.started[0].ctl / "requests" / "2.json").exists()  # refused: file removed


def test_child_above_step_tier_refused(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(requests={1: body("sonnet")})})
    cfg, sha = approved(tmp_path, {"steps": [step("a", model="haiku")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "DONE"}
    assert [j.job_id for j in sp.started] == ["a"]
    assert not (sp.started[0].ctl / "requests" / "1.json").exists()


def test_child_tokens_charge_the_step_budget(tmp_path: Path) -> None:
    big = json.dumps(
        {"type": "assistant", "message": {"id": "m", "usage": {"input_tokens": 5000}}}
    )
    procs: Dict[str, FakeProc] = {
        "a": worker(requests={1: body()}, lines=[lambda: "", lambda: "", lambda: ""]),
        "a.1": worker(lines=[big]),
    }
    sp = FakeSpawner(procs)
    cfg, sha = approved(tmp_path, {"steps": [step("a"), step("b", ["a"])]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_BUDGET", "b": "NOT_RUN"}
    assert agent_refs(cfg) == []


def test_child_report_with_token_fails_the_step(tmp_path: Path) -> None:
    sp = FakeSpawner(
        {
            "a": worker(requests={1: body()}),
            "a.1": worker(report="leak " + TOKEN.decode() + "\n"),
        }
    )
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp)
    assert go(cfg, sha) == {"a": "FAILED_SECRET"}
    assert not (cfg.bridge / "reports" / "demo" / "jobs" / "a.1").exists()
    assert not (sp.started[0].ctl / "children" / "1").exists()
    assert agent_refs(cfg) == []


# ---- review r1 F1: a child waiting for a slot can never hang the step ----------------


def _run_in_thread(cfg, sha):  # type: ignore[no-untyped-def]
    res: Dict[str, str] = {}
    t = threading.Thread(target=lambda: res.update(go(cfg, sha)), daemon=True)
    t.start()
    return t, res


def test_child_waiting_for_a_slot_is_cancelled_when_the_parent_ends(tmp_path: Path) -> None:
    sp = FakeSpawner({"a": worker(requests={1: body()})})
    cfg, sha = approved(tmp_path, {"steps": [step("a")]}, spawner=sp)
    cfg.caps["haiku"] = 0  # the child can never get a slot
    t, res = _run_in_thread(cfg, sha)
    t.join(10)
    assert not t.is_alive(), "run_plan hung on a child waiting for a slot"
    assert res == {"a": "DONE"}
    assert [j.job_id for j in sp.started] == ["a"]
    assert "CHILD_CANCELLED" in ledger_text(cfg)


def test_child_slot_wait_respects_wall_time(tmp_path: Path) -> None:
    clk = FakeClock()
    holder: Dict[str, FakeProc] = {}
    seen: Dict[str, bool] = {}

    def stall() -> str:  # the parent stays quiet until the child's wait kills it
        end = time.time() + 3
        while not holder["a"].killed and time.time() < end:
            time.sleep(0.005)
        seen["killed"] = holder["a"].killed
        return ""

    holder["a"] = worker(requests={1: body()}, lines=[stall])
    sp = FakeSpawner({"a": holder["a"]})
    cfg, sha = approved(
        tmp_path, {"steps": [step("a", wall_time=60)]}, spawner=sp, clock=clk
    )
    cfg.caps["haiku"] = 0

    def later() -> None:
        while not clk.sleeps:  # the child is polling for a slot
            time.sleep(0.005)
        clk.advance(100)

    threading.Thread(target=later, daemon=True).start()
    t, res = _run_in_thread(cfg, sha)
    t.join(10)
    assert not t.is_alive() and res == {"a": "FAILED_BUDGET"}
    assert seen["killed"] is True  # the child's wait set the abort, not the parent's own tick
