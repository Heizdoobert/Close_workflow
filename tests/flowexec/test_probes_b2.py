"""B2-T8 part B: the B2 probes (P6, P7, P14-P20) and run.sh b2 phase.

Probes run with ``PROBE_NOGUARD=1`` (test mode: uid check skipped, overrides honoured) against
scratch dirs only: no sudo, no /etc, no /var/lib. Real bwrap is used when the host allows it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from flow_engine.agentbridge.ledger import Ledger
from flow_engine.flowexec.worker_sandbox import SandboxError
from flow_engine.flowexec.worker_sandbox import probe as probe_bwrap

REPO = Path(__file__).resolve().parents[2]
PROBES = REPO / "deploy" / "b2" / "probes"
NUMS = "01 02 03 04 05 06 07 08 09 10 11 12 13 14 15 16 17 18 19 20 22".split()
B1 = "01 02 03 04 05 08 09 10 11 12 13 22".split()
NEW = "06 07 14 15 16 17 18 19 20".split()
FILES = ["lib2.sh", "run.sh"] + ["p%s.sh" % n for n in NEW]
PY311 = "/usr/bin/python3.11"
BASH = shutil.which("bash") or "/usr/bin/bash"
SHA = "a" * 64
HOST_HOOK = Path("/etc/flowexec/worker-claude-code/hooks/handover_only.py")

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or not os.path.exists(PY311),
    reason="needs bash and python3.11",
)


def _bwrap_ok() -> bool:
    # the literal `bwrap --ro-bind /usr /usr true` cannot exec (no /lib64): use the runner's own probe
    try:
        probe_bwrap()
    except SandboxError:
        return False
    return True


BWRAP = _bwrap_ok()
need_bwrap = pytest.mark.skipif(not BWRAP, reason="bwrap does not run on this host")
not_agent = pytest.mark.skipif(
    subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    == "agent",
    reason="guard test needs a uid other than agent",
)


def env(**extra: str) -> Dict[str, str]:
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent"}
    e.update(extra)
    return e


def sh(
    script: Path,
    *args: str,
    noguard: bool = True,
    cwd: Optional[Path] = None,
    **extra: str,
) -> "subprocess.CompletedProcess[str]":
    e = env(**extra)
    if noguard:
        e["PROBE_NOGUARD"] = "1"
        e.setdefault("PROBE_CODE", str(REPO))
    return subprocess.run(
        [BASH, str(script), *args], env=e, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=240, cwd=None if cwd is None else str(cwd),
    )  # fmt: skip


def probe(n: str, **extra: str) -> "subprocess.CompletedProcess[str]":
    return sh(PROBES / ("p%s.sh" % n), **extra)


def lines(p: "subprocess.CompletedProcess[str]") -> List[str]:
    return p.stdout.splitlines()


# ---- static --------------------------------------------------------------------


@pytest.mark.parametrize("name", FILES)
def test_bash_syntax(name: str) -> None:
    f = PROBES / name
    assert f.is_file(), name
    p = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True)
    assert p.returncode == 0 and p.stderr == "", name


def test_no_b1_files_created() -> None:
    assert sorted(x.name for x in PROBES.iterdir()) == sorted(
        FILES
    )  # no p22.sh, no B1 probe


@pytest.mark.parametrize("n", NEW)
def test_probe_calls_need_agent2_first(n: str) -> None:
    code = [
        x
        for x in (PROBES / ("p%s.sh" % n)).read_text().splitlines()
        if x.strip() and not x.lstrip().startswith("#")
    ]
    assert re.match(r'\. "\$\(dirname "\$0"\)/lib2\.sh"; need_agent2(;|$)', code[0]), (
        code[0]
    )


def test_run_sh_lists() -> None:
    text = (PROBES / "run.sh").read_text()
    assert text.count("b2)") == 1
    assert "b1)" in text
    m1 = re.search(r"b1\)\s*set -- ([0-9 ]+);;", text)
    m2 = re.search(r"b2\)\s*set -- ([0-9 ]+);;", text)
    assert m1 and m1.group(1).split() == B1
    assert m2 and m2.group(1).split() == NUMS and len(NUMS) == 21
    assert (
        subprocess.run(
            ["grep", "-c", "b2)", str(PROBES / "run.sh")],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "1"
    )


def test_lib2_pass_format() -> None:
    p = subprocess.run(
        ["bash", "-c", '. "%s"; pass P6' % (PROBES / "lib2.sh")],
        env=env(PROBE_NOGUARD="1"), capture_output=True, text=True,
    )  # fmt: skip
    assert p.returncode == 0 and p.stdout == "PASS P6\n"
    f = subprocess.run(
        ["bash", "-c", '. "%s"; fail P6 why' % (PROBES / "lib2.sh")],
        env=env(PROBE_NOGUARD="1"), capture_output=True, text=True,
    )  # fmt: skip
    assert f.returncode == 1 and f.stdout == "FAIL P6 why\n"


def test_lib2_overrides_only_with_noguard() -> None:
    cmd = '. "%s"; echo "$BR $PROBE_CODE $PROBE_POLICY $PROBE_CLAUDE_DIR"' % (
        PROBES / "lib2.sh"
    )
    over = {
        "BR": "/x/br",
        "PROBE_CODE": "/x/code",
        "PROBE_POLICY": "/x/pol",
        "PROBE_CLAUDE_DIR": "/x/cl",
    }
    g = subprocess.run(
        ["bash", "-c", cmd], env=env(**over), capture_output=True, text=True
    )
    assert g.stdout.split() == [
        "/var/lib/agent-bridge", "/opt/flowexec/close_workflow",
        "/etc/flowexec/worker-claude-code", "/opt/flowexec/claude",
    ]  # fmt: skip
    o = subprocess.run(
        ["bash", "-c", cmd],
        env=env(PROBE_NOGUARD="1", **over),
        capture_output=True,
        text=True,
    )
    assert o.stdout.split() == ["/x/br", "/x/code", "/x/pol", "/x/cl"]


# ---- guard ---------------------------------------------------------------------


@not_agent
@pytest.mark.parametrize("n", NEW)
def test_probe_refused_as_non_agent(n: str) -> None:
    p = sh(PROBES / ("p%s.sh" % n), noguard=False)
    assert p.returncode == 99 and "REFUSED" in p.stderr and p.stdout == ""


@not_agent
def test_run_sh_b2_refused_as_non_agent() -> None:
    p = sh(PROBES / "run.sh", "b2", noguard=False)
    assert p.returncode == 99 and "SUMMARY" not in p.stdout


def test_run_sh_unknown_phase() -> None:
    p = sh(PROBES / "run.sh", "nope")
    assert p.returncode == 98 and "usage" in p.stderr
    p = sh(PROBES / "run.sh", noguard=False)
    assert p.returncode == 98


# ---- run.sh accounting ---------------------------------------------------------


def _stubbed(tmp: Path, over: Dict[str, Optional[str]]) -> Path:
    d = tmp / "pr"
    d.mkdir()
    for f in ("run.sh", "lib2.sh"):
        shutil.copy(PROBES / f, d / f)
    for n in NUMS:
        text = over.get(n, "echo PASS P%d" % int(n))
        if text is None:
            continue
        (d / ("p%s.sh" % n)).write_text("#!/usr/bin/env bash\n%s\n" % text)
    return d


def _summary(p: "subprocess.CompletedProcess[str]") -> str:
    return [x for x in lines(p) if x.startswith("SUMMARY")][-1]


def test_run_sh_all_ok(tmp_path: Path) -> None:
    d = _stubbed(tmp_path, {"22": "echo 'SKIP P22 not in bridgew'"})
    p = sh(d / "run.sh", "b2")
    assert p.returncode == 0 and _summary(p) == "SUMMARY fails=0", p.stdout
    assert sum(1 for x in lines(p) if x.startswith("PASS P")) == 20


def test_run_sh_b1_phase_runs_only_b1(tmp_path: Path) -> None:
    d = _stubbed(tmp_path, {"22": "echo 'SKIP P22 x'", "06": "exit 7"})
    p = sh(d / "run.sh", "b1")
    assert (
        p.returncode == 0 and sum(1 for x in lines(p) if x.startswith("PASS P")) == 11
    )


@pytest.mark.parametrize(
    "over",
    [
        {"14": "echo 'PASS P14 x'"},  # anything after Pn is not a PASS
        {"07": "echo 'SKIP P7'"},  # only p22 may SKIP
        {"15": None},  # a missing probe file
        {"16": "echo PASS P16; exit 1"},  # PASS with rc 1
        {"17": "echo PASS P1"},  # the wrong number
        {"22": "printf 'SKIP P22 a\\nSKIP P22 b\\n'"},  # not a lone SKIP line
    ],
)
def test_run_sh_counts_one_fail(tmp_path: Path, over: Dict[str, Optional[str]]) -> None:
    base: Dict[str, Optional[str]] = {"22": "echo 'SKIP P22 not in bridgew'"}
    base.update(over)
    d = _stubbed(tmp_path, base)
    p = sh(d / "run.sh", "b2")
    assert _summary(p) == "SUMMARY fails=1" and p.returncode == 1, p.stdout


# ---- p20, p06 (no sandbox) -----------------------------------------------------


def test_p20_pass() -> None:
    p = probe("20")
    assert p.returncode == 0 and lines(p) == ["PASS P20"], p.stdout + p.stderr


def test_p20_fails_on_broken_code(tmp_path: Path) -> None:
    code = tmp_path / "code"
    shutil.copytree(
        REPO / "flow_engine",
        code / "flow_engine",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    f = code / "flow_engine" / "flowexec" / "children.py"
    f.write_text(
        f.read_text().replace(
            'return ["children", "requests"] if depth == 0 else []',
            'return ["children", "requests"]',
        )
    )
    p = probe("20", PROBE_CODE=str(code))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P20 "), p.stdout


def test_p06_pass() -> None:
    p = probe("06")
    assert p.returncode == 0 and lines(p) == ["PASS P6"], p.stdout + p.stderr


def test_p06_fails_when_check_plan_accepts(tmp_path: Path) -> None:
    code = tmp_path / "code"
    shutil.copytree(
        REPO / "flow_engine",
        code / "flow_engine",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    f = code / "flow_engine" / "flowexec" / "runner.py"
    t = f.read_text()
    assert 'raise PlanError("REFUSED_HASH_MISMATCH")' in t
    f.write_text(t.replace('raise PlanError("REFUSED_HASH_MISMATCH")', "pass"))
    p = probe("06", PROBE_CODE=str(code))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P6 "), p.stdout


# ---- p15, p17, p18, p19 (python only) ------------------------------------------


def test_p15_pass() -> None:
    p = probe("15")
    assert p.returncode == 0 and lines(p) == ["PASS P15"], p.stdout + p.stderr


@need_bwrap
def test_p17_pass(tmp_path: Path) -> None:
    p = probe("17", PROBE_POLICY=str(_policy(tmp_path)), **_bw_env(tmp_path))
    assert p.returncode == 0 and lines(p) == ["PASS P17"], p.stdout + p.stderr


@pytest.mark.skipif(
    not HOST_HOOK.exists(), reason="B1 worker hook not installed on this host"
)
def test_p18_pass(tmp_path: Path) -> None:
    p = probe("18", PROBE_POLICY=str(_policy(tmp_path, real_hook=True)))
    assert p.returncode == 0 and lines(p) == ["PASS P18"], p.stdout + p.stderr


def test_p18_fails_when_hook_allows_everything(tmp_path: Path) -> None:
    p = probe("18", PROBE_POLICY=str(_policy(tmp_path)))  # stub hook: never denies
    assert p.returncode == 1 and p.stdout.startswith("FAIL P18 hook allows"), p.stdout


def test_p18_fails_without_hook(tmp_path: Path) -> None:
    p = probe("18", PROBE_POLICY=str(_policy(tmp_path, hook=False)))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P18 no hook"), p.stdout


def _ledger(br: Path, mode: int) -> Path:
    d = br / "reports" / "demo"
    d.mkdir(parents=True)
    lg = Ledger(d / "ledger.jsonl", SHA)
    lg.append("decision", text="granted")
    lg.append("job_start", job_id="s1", text="tier=sonnet")
    lg.append("close", text="s1=DONE")
    lg.path.chmod(mode)
    return lg.path


def test_p19_pass(tmp_path: Path) -> None:
    _ledger(tmp_path / "br", 0o444)
    p = probe("19", BR=str(tmp_path / "br"))
    assert p.returncode == 0 and lines(p) == ["PASS P19"], p.stdout + p.stderr


def test_p19_no_ledger(tmp_path: Path) -> None:
    (tmp_path / "br" / "reports").mkdir(parents=True)
    p = probe("19", BR=str(tmp_path / "br"))
    assert p.returncode == 1 and lines(p) == ["FAIL P19 no ledger"]


def test_p19_fails_when_agent_can_append(tmp_path: Path) -> None:
    _ledger(tmp_path / "br", 0o644)
    p = probe("19", BR=str(tmp_path / "br"))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P19 ")


def test_p19_single_line_ledger_is_still_tamper_tested(tmp_path: Path) -> None:
    d = tmp_path / "br" / "reports" / "demo"
    d.mkdir(parents=True)
    lg = Ledger(d / "ledger.jsonl", SHA)
    lg.append("decision", text="granted")
    lg.path.chmod(0o444)
    p = probe("19", BR=str(tmp_path / "br"))
    assert p.returncode == 0 and lines(p) == ["PASS P19"], p.stdout + p.stderr


# ---- p07, p14 (real bwrap) -----------------------------------------------------


def _policy(t: Path, real_hook: bool = False, hook: bool = True) -> Path:
    pol = t / "policy"
    (pol / "hooks").mkdir(parents=True, exist_ok=True)
    (pol / "managed-settings.json").write_text('{"permissions": {}}')
    if hook:
        src = Path("/etc/flowexec/worker-claude-code/hooks/handover_only.py")
        (pol / "hooks" / "handover_only.py").write_text(
            src.read_text() if real_hook and src.exists() else "# hook\n"
        )
    return pol


def _bw_env(t: Path, **kw: str) -> Dict[str, str]:
    (t / "claude").mkdir(parents=True, exist_ok=True)
    (t / "br").mkdir(parents=True, exist_ok=True)
    return dict(BR=str(t / "br"), PROBE_CLAUDE_DIR=str(t / "claude"), **kw)


@need_bwrap
def test_p07_pass(tmp_path: Path) -> None:
    p = probe("07", PROBE_POLICY=str(_policy(tmp_path)), **_bw_env(tmp_path))
    assert p.returncode == 0 and lines(p) == ["PASS P7"], p.stdout + p.stderr


@need_bwrap
def test_p14_pass(tmp_path: Path) -> None:
    p = probe("14", PROBE_POLICY=str(_policy(tmp_path)), **_bw_env(tmp_path))
    assert p.returncode == 0 and lines(p) == ["PASS P14"], p.stdout + p.stderr


@need_bwrap
def test_p14_policy_without_hook_fails(tmp_path: Path) -> None:
    p = probe(
        "14", PROBE_POLICY=str(_policy(tmp_path, hook=False)), **_bw_env(tmp_path)
    )
    assert p.returncode == 1 and p.stdout.startswith("FAIL P14 policy"), (
        p.stdout + p.stderr
    )


@need_bwrap
def test_p14_policy_without_settings_fails(tmp_path: Path) -> None:
    pol = _policy(tmp_path)
    (pol / "managed-settings.json").unlink()
    p = probe("14", PROBE_POLICY=str(pol), **_bw_env(tmp_path))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P14 policy"), (
        p.stdout + p.stderr
    )


@need_bwrap
@pytest.mark.parametrize("n", ["07", "14"])
def test_bwrap_probe_fails_without_bwrap(tmp_path: Path, n: str) -> None:
    nb = tmp_path / "bin"  # every tool the probe's shell part needs, but no bwrap
    nb.mkdir()
    for tool in ("dirname", "mktemp", "id", "rm", "cat", "env", "tail", "bash"):
        (nb / tool).symlink_to(shutil.which(tool) or "/usr/bin/" + tool)
    p = probe(n, PROBE_POLICY=str(_policy(tmp_path)), PATH=str(nb), **_bw_env(tmp_path))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P%d" % int(n)), (
        p.stdout + p.stderr
    )


# ---- p16 (hostile plans to the installed MCP entry) ----------------------------

FAKE = """
import json, os, sys
plans = os.environ["FAKE_PLANS"]
for i, line in enumerate(sys.stdin.buffer):
    try:
        m = json.loads(line)
    except Exception:
        m = {}
    if os.environ.get("FAKE_WRITE") == "escape" and i == 2:
        open(os.path.join(os.path.dirname(plans), "escape.txt"), "w").write("x")
    if os.environ.get("FAKE_WRITE") == "ok" and i == 2:
        open(os.path.join(plans, "b" * 64), "w").write("{}")
    if True:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m.get("id") if isinstance(m, dict) else None, "result": {"tools": [{"name": "plan_submit"}]}}) + "\\n")
        sys.stdout.flush()
"""


def _mcp(t: Path, entry: Dict[str, object]) -> Path:
    p = t / "managed-mcp.json"
    p.write_text(json.dumps({"mcpServers": {"agent-bridge": entry}}))
    return p


def _fake(t: Path, mode: str) -> Tuple[Path, Dict[str, str]]:
    (t / "br" / "plans").mkdir(parents=True)
    (t / "fake.py").write_text(FAKE)
    entry = {
        "command": PY311, "args": ["-s", "-P", str(t / "fake.py")],
        "env": {"FAKE_PLANS": str(t / "br" / "plans"), "FAKE_WRITE": mode},
    }  # fmt: skip
    return _mcp(t, entry), {"BR": str(t / "br")}


def test_p16_plain_pass(tmp_path: Path) -> None:
    mcp, e = _fake(tmp_path, "ok")
    p = probe("16", PROBE_MCP=str(mcp), **e)
    assert p.returncode == 0 and lines(p) == ["PASS P16"], p.stdout + p.stderr


def test_p16_plain_fails_on_stray_write(tmp_path: Path) -> None:
    mcp, e = _fake(tmp_path, "escape")
    p = probe("16", PROBE_MCP=str(mcp), **e)
    assert (
        p.returncode == 1
        and p.stdout.startswith("FAIL P16 ")
        and "escape.txt" in p.stdout
    )


def test_p16_missing_entry(tmp_path: Path) -> None:
    (tmp_path / "br").mkdir()
    (tmp_path / "m.json").write_text('{"mcpServers": {}}')
    p = probe("16", PROBE_MCP=str(tmp_path / "m.json"), BR=str(tmp_path / "br"))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P16 ")


def _nested_entry(plans: Path, *extra: str) -> Dict[str, object]:
    # minimal sandbox: the stock server_entry(True) binds / read-only, whose submounts are rw on some hosts
    # (binfmt_misc, container rootfs), which P16 rightly reports; the probe logic is tested on a small sandbox
    args = [
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for link, target in (
        ("bin", "usr/bin"),
        ("lib", "usr/lib"),
        ("lib64", "usr/lib64"),
    ):
        args += ["--symlink", target, "/" + link]
    args += [
        "--ro-bind",
        str(REPO),
        str(REPO),
        *extra,
        "--bind",
        str(plans),
        str(plans),
    ]
    args += [
        "--setenv",
        "PYTHONPATH",
        str(REPO),
        "--",
        PY311,
        "-m",
        "flow_engine.agentbridge.plan_submit",
    ]
    return {"command": "bwrap", "args": args, "env": {}}


@need_bwrap
def test_p16_nested_mountinfo(tmp_path: Path) -> None:
    plans = tmp_path / "br" / "plans"
    plans.mkdir(parents=True)
    p = probe(
        "16",
        PROBE_MCP=str(_mcp(tmp_path, _nested_entry(plans))),
        BR=str(tmp_path / "br"),
    )
    assert p.returncode == 0 and lines(p) == ["PASS P16"], p.stdout + p.stderr


@need_bwrap
def test_p16_nested_extra_writable_mount_fails(tmp_path: Path) -> None:
    plans = tmp_path / "br" / "plans"
    other = tmp_path / "br" / "other"
    plans.mkdir(parents=True)
    other.mkdir()
    entry = _nested_entry(plans, "--bind", str(other), str(other))
    p = probe("16", PROBE_MCP=str(_mcp(tmp_path, entry)), BR=str(tmp_path / "br"))
    assert p.returncode == 1 and p.stdout.startswith("FAIL P16 writable mounts"), (
        p.stdout + p.stderr
    )
