"""B2-T2 agent-bridge CLI tests (spec 5.2, R2 sanitising, D-7)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from planfix import mkplan, pol

import flow_engine.agentbridge.cli as cli
from flow_engine.agentbridge.cli import (
    approve,
    render_summary,
    safe,
    sensitive_paths,
    status,
)
from flow_engine.agentbridge.grants import check_grant
from flow_engine.agentbridge.ledger import Ledger
from flow_engine.agentbridge.planschema import Policy, sha256_hex, validate_plan

ROOT = Path(__file__).resolve().parents[2]
BAD_BRIEF = "JOB: a\x1b[31m\nDELIVERABLE: b\nSECRETS: none\nGRANTED forged\x1b[2J"


def setup(
    t: Path, patch: Optional[Dict[str, object]] = None, secrets: bool = False
) -> Tuple[Path, str, Policy]:
    bridge = t / "bridge"
    (bridge / "plans").mkdir(parents=True)
    g = bridge / "grants"
    g.mkdir()
    g.chmod(0o750)
    raw = mkplan(patch)
    sha = sha256_hex(raw)
    (bridge / "plans" / sha).write_bytes(raw)
    return bridge, sha, pol(t, secrets=secrets)


class Run:
    def __init__(self, bridge: Path, sha: str, policy: Policy, answer: str, tty: bool = True):
        self.out: List[str] = []
        self.before_prompt: Optional[List[str]] = None
        self.prompt = ""

        def confirm(p: str) -> str:
            self.before_prompt = list(self.out)
            self.prompt = p
            return answer

        self.rc = approve(
            sha,
            bridge=bridge,
            now=1000.0,
            confirm=confirm,
            show=self.out.append,
            policy=policy,
            tty_ok=lambda: tty,
        )

    @property
    def text(self) -> str:
        return "\n".join(self.out)


def _grants(bridge: Path) -> List[str]:
    return os.listdir(bridge / "grants")


def test_show_before_confirm_and_grant(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path, {"steps.0.secrets": ["TOK_A"]}, secrets=True)
    r = Run(bridge, sha, p, sha[:12])
    assert r.rc == 0
    assert r.before_prompt is not None
    shown = "\n".join(r.before_prompt)
    assert "TOK_A" in shown and sha in shown
    assert sha[:12] in r.prompt and sha in r.prompt
    assert check_grant(sha, bridge / "grants", 1001.0, os.getuid()).sha256 == sha
    assert f"GRANTED {sha} expires_at {1000.0 + 86400}" in r.out[-1]
    assert not any(n.startswith(".tmp") for n in _grants(bridge))


def test_secret_name_before_brief(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path, {"steps.0.secrets": ["TOK_A"]}, secrets=True)
    r = Run(bridge, sha, p, "no")
    assert r.text.index("TOK_A") < r.text.index("JOB:")
    assert r.text.startswith("SECRETS")


@pytest.mark.parametrize("ans", ["", "nope"])
def test_wrong_confirmation(tmp_path: Path, ans: str) -> None:
    bridge, sha, p = setup(tmp_path)
    r = Run(bridge, sha, p, ans)
    assert r.rc != 0 and _grants(bridge) == [] and "NOT_CONFIRMED" in r.text


def test_11_chars_rejected(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    r = Run(bridge, sha, p, sha[:11])
    assert r.rc != 0 and _grants(bridge) == []


def test_13_chars_rejected(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    r = Run(bridge, sha, p, sha[:13])
    assert r.rc != 0 and _grants(bridge) == []


def test_confirm_with_spaces(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    assert Run(bridge, sha, p, f"  {sha[:12]} \t").rc == 0


def test_not_human_reads_nothing(tmp_path: Path) -> None:
    calls: List[str] = []
    out: List[str] = []
    rc = approve(
        "a" * 64,
        bridge=tmp_path / "missing",
        now=1.0,
        confirm=lambda p: calls.append(p) or "",
        show=out.append,
    )  # default tty_ok under pytest
    assert rc == 2 and calls == [] and "NOT_HUMAN" in out[0]
    r = Run(*setup(tmp_path), answer="x", tty=False)
    assert r.rc == 2 and r.before_prompt is None and "NOT_HUMAN" in r.text


def test_not_human_subprocess_pipes(tmp_path: Path) -> None:
    r = subprocess.run(
        [sys.executable, "-B", "-m", "flow_engine.agentbridge.cli", "approve", "a" * 64],
        stdin=subprocess.PIPE,
        capture_output=True,
        env={"PYTHONPATH": str(ROOT)},
        cwd=tmp_path,
        timeout=30,
    )
    assert r.returncode == 2 and b"NOT_HUMAN" in r.stdout + r.stderr


def test_bad_sha(tmp_path: Path) -> None:
    bridge, _, p = setup(tmp_path)
    out: List[str] = []
    rc = approve("../x", bridge=bridge, now=1.0, confirm=lambda s: "", show=out.append, policy=p, tty_ok=lambda: True)
    assert rc == 1 and out == ["BAD_SHA"]


def test_hash_mismatch(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    other = "c" * 64
    (bridge / "plans" / sha).rename(bridge / "plans" / other)
    r = Run(bridge, other, p, other[:12])
    assert r.rc != 0 and "REFUSED_HASH_MISMATCH" in r.text and _grants(bridge) == []
    assert r.before_prompt is None


def test_repo_not_listed(tmp_path: Path) -> None:
    bridge, sha, _ = setup(tmp_path)
    r = Run(bridge, sha, pol(tmp_path, listed=["Other"]), sha[:12])
    assert r.rc != 0 and "BAD_REPO" in r.text and _grants(bridge) == []
    assert r.before_prompt is None


def test_bad_brief_code_kept(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path, {"steps.0.brief": "no job here"})
    r = Run(bridge, sha, p, sha[:12])
    assert r.rc != 0 and "BAD_BRIEF" in r.text and _grants(bridge) == []


def test_plan_unreadable_and_symlink(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    real = tmp_path / "elsewhere"
    (bridge / "plans" / sha).rename(real)
    (bridge / "plans" / sha).symlink_to(real)
    r = Run(bridge, sha, p, sha[:12])
    assert r.rc != 0 and "PLAN_UNREADABLE" in r.text and _grants(bridge) == []
    r = Run(tmp_path / "nobridge", sha, p, sha[:12])
    assert r.rc != 0 and "PLAN_UNREADABLE" in r.text


def test_plan_fifo_does_not_hang(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    (bridge / "plans" / sha).unlink()
    os.mkfifo(bridge / "plans" / sha)
    r = Run(bridge, sha, p, sha[:12])
    assert r.rc != 0 and "PLAN_UNREADABLE" in r.text


def test_grant_oserror_is_reported(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    (bridge / "grants").rmdir()
    r = Run(bridge, sha, p, sha[:12])
    assert r.rc == 1 and not r.text.startswith("GRANTED")


# ---- R2: terminal injection -------------------------------------------------


def test_title_injection(tmp_path: Path) -> None:
    title = "\x1b]0;pwn\x07\x1b[2J\u202e\r\n SECRETS: none"
    bridge, sha, p = setup(tmp_path, {"title": title})
    r = Run(bridge, sha, p, "no")
    for bad in ("\x1b", "\x07", "\r", "\u202e"):
        assert bad not in r.text
    assert [x for x in r.text.split("\n") if x.startswith("SECRETS")] == ["SECRETS"]
    assert "\\x1b" in r.text and "\\u202e" in r.text


def test_brief_injection(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path, {"steps.0.brief": BAD_BRIEF})
    r = Run(bridge, sha, p, "no")
    assert "\x1b" not in r.text
    lines = r.text.split("\n")
    i = lines.index("BRIEFS")
    body = [x for x in lines[i + 1 : -1] if not x.startswith("BRIEF ")]
    assert lines[-1] == "NOT_CONFIRMED"
    assert len(body) == 4 and all(x.startswith("  | ") for x in body)
    assert [x for x in lines if x.startswith("SECRETS")] == ["SECRETS"]
    assert not any(x.startswith(("GRANTED", "JOB:")) for x in lines)


@pytest.mark.parametrize(
    "src,want",
    [
        ("a\x9bb", "a\\x9bb"),
        ("a\x7fb", "a\\x7fb"),
        ("a\tb", "a\\x09b"),
        ("a\u2028b", "a\\u2028b"),
        ("a\U000e0041b", "a\\U000e0041b"),
        ("a\x1bb", "a\\x1bb"),
        ("a\rb", "a\\x0db"),
        ("a\u202eb\u2066", "a\\u202eb\\u2066"),
        ("a\ud800b", "a\\ud800b"),
        ("plain ünï ok", "plain ünï ok"),
    ],
)
def test_safe_cases(src: str, want: str) -> None:
    assert safe(src) == want and safe(src, multiline=True) == want


def test_safe_newline() -> None:
    assert safe("a\nb") == "a\\x0ab"
    assert safe("a\nb\r\x1b", multiline=True) == "a\nb\\x0d\\x1b"


def test_render_summary_fields(tmp_path: Path) -> None:
    bridge, sha, p = setup(
        tmp_path,
        {
            "steps.0.secrets": ["TOK_A", "TOK_B"],
            "steps.0.inputs": [{"path": "/var/lib/agent-bridge/reports/x/y.md", "sha256": "d" * 64}],
        },
        secrets=True,
    )
    plan = validate_plan((bridge / "plans" / sha).read_bytes(), p)
    s = render_summary(plan)
    assert s.split("\n")[0] == "SECRETS" and "  s1: TOK_A, TOK_B" in s
    for want in (
        "demo", "Demo plan", "Close_workflow", "a" * 40, sha, "1000", "sonnet", "60",
        "agent/demo/s1", "/var/lib/agent-bridge/reports/x/y.md " + "d" * 64,
    ):  # fmt: skip
        assert want in s, want
    assert s.index("SECRETS") < s.index("plan_id") < s.index("BRIEFS")
    none = render_summary(validate_plan(mkplan(), p))
    assert "  s1: (none)" in none or "  (none)" in none


def test_token_cap_is_sum(tmp_path: Path) -> None:
    import copy

    from planfix import base

    doc = copy.deepcopy(base())
    s2 = copy.deepcopy(doc["steps"][0])
    s2.update(id="s2", token_budget=234, target_branch="agent/demo/s2")
    doc["steps"].append(s2)
    plan = validate_plan(json.dumps(doc).encode(), pol(tmp_path))
    assert re.search(r"token_cap\D*1234", render_summary(plan))


# ---- status -----------------------------------------------------------------


def _snapshot(d: Path) -> List[Tuple[str, int, int]]:
    return sorted(
        (str(x.relative_to(d)), x.stat().st_mtime_ns, x.stat().st_size) for x in d.rglob("*")
    )


def test_status_states(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    from flow_engine.agentbridge.grants import write_grant

    u = os.getuid()
    assert f"{sha} PENDING_APPROVAL demo Demo plan" in status(bridge, 1000.0, p, expect_uid=u)
    write_grant(sha, bridge / "grants", 1000.0, tty_ok=lambda: True)
    out = status(bridge, 1001.0, p, expect_uid=u)
    assert f"{sha} GRANTED until {1000.0 + 86400}" in out and "demo" in out
    assert f"{sha} EXPIRED" in status(bridge, 1000.0 + 86401, p, expect_uid=u)
    assert "PENDING_APPROVAL" in status(bridge, 1001.0, p, expect_uid=u + 1)


def test_status_mismatch_ignored_and_readonly(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    (bridge / "plans" / ("e" * 64)).write_bytes(mkplan({"title": "other"}))
    (bridge / "plans" / "x\x1b[2Jname").write_text("hi")
    (bridge / "plans" / ("f" * 64)).mkdir()
    before = _snapshot(bridge)
    out = status(bridge, 1000.0, p)
    assert _snapshot(bridge) == before
    assert f"{'e' * 64} REFUSED_HASH_MISMATCH" in out
    assert "IGNORED x\\x1b[2Jname" in out and "\x1b" not in out
    assert f"{'f' * 64} PLAN_UNREADABLE" in out


def test_status_plan_error_code_and_title_escaped(tmp_path: Path) -> None:
    bridge, sha, _ = setup(tmp_path, {"title": "t\x1b[2J"})
    assert f"{sha} BAD_REPO" in status(bridge, 1.0, pol(tmp_path, listed=["Other"]))
    out = status(bridge, 1.0, pol(tmp_path))
    assert "\x1b" not in out and "t\\x1b[2J" in out


def test_status_missing_plans_dir(tmp_path: Path) -> None:
    assert "NO_PLANS_DIR" in status(tmp_path, 1.0)


# ---- status: refusals (B2-T5 S9) ---------------------------------------------------


def _refusals(bridge: Path, *lines: str, raw: bytes = b"") -> None:
    (bridge / "reports").mkdir(exist_ok=True)
    (bridge / "reports" / "refusals.jsonl").write_bytes(
        raw or "".join(x + "\n" for x in lines).encode()
    )


def _row(i: int, sha: str = "a" * 64, code: str = "BAD_REPO") -> str:
    return json.dumps({"ts": 1000.5 + i, "sha": sha, "code": code})


def test_status_lists_last_20_refusals(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    _refusals(bridge, *[_row(i, code="C%d" % i) for i in range(30)])
    out = status(bridge, 1.0, p).split("\n")
    assert out.index("REFUSALS") > out.index(next(x for x in out if x.startswith(sha)))
    tail = out[out.index("REFUSALS") + 1 :]
    assert len(tail) == 20 and tail[0] == f"{1010.5} {'a' * 64} C10" and tail[-1].endswith(" C29")


def test_status_refusals_sanitised_and_malformed(tmp_path: Path) -> None:
    bridge, _sha, p = setup(tmp_path)
    evil = json.dumps({"ts": 1.0, "sha": "a" * 64, "code": "X\x1b[2JGRANTED forged"})
    _refusals(
        bridge,
        "not json", "[1]", json.dumps({"ts": "x", "sha": "a", "code": "b"}),
        json.dumps({"ts": 1, "sha": "a", "code": 5}), evil, _row(1),
    )  # fmt: skip
    out = status(bridge, 1.0, p)
    tail = out.split("REFUSALS\n", 1)[1].split("\n")
    assert tail[:4] == ["BAD_LINE"] * 4 and "\x1b" not in out
    assert tail[4] == "1.0 " + "a" * 64 + " X\\x1b[2JGRANTED forged" and tail[5].endswith(" BAD_REPO")


def test_status_without_refusals_prints_nothing_extra(tmp_path: Path) -> None:
    bridge, _sha, p = setup(tmp_path)
    assert "REFUSALS" not in status(bridge, 1.0, p)
    _refusals(bridge, raw=b"")
    assert "REFUSALS" not in status(bridge, 1.0, p)


def test_status_refusals_symlink_and_cap(tmp_path: Path) -> None:
    bridge, _sha, p = setup(tmp_path)
    (bridge / "reports").mkdir()
    (tmp_path / "real").write_text(_row(1) + "\n")
    (bridge / "reports" / "refusals.jsonl").symlink_to(tmp_path / "real")
    assert "REFUSALS" not in status(bridge, 1.0, p)
    (bridge / "reports" / "refusals.jsonl").unlink()
    big = ("z" * 300 + "\n") * 2000 + _row(7, code="LAST") + "\n"  # about 600 KiB
    _refusals(bridge, raw=big.encode())
    tail = status(bridge, 1.0, p).split("REFUSALS\n", 1)[1].split("\n")
    assert len(tail) == 20 and tail[-1].endswith(" LAST") and tail[0] == "BAD_LINE"


# ---- sensitive_paths --------------------------------------------------------


def test_sensitive_paths() -> None:
    assert sensitive_paths(["a/b", ".githooks/x", "x/hooks/y"]) == [".githooks/x", "x/hooks/y"]
    assert sensitive_paths(
        [".claude/a", "CLAUDE.md", "sub/Claude.md", ".mcp.json", "d/.MCP.json", "src/hookshot/x", "ok"]
    ) == [".claude/a", "CLAUDE.md", "sub/Claude.md", ".mcp.json", "d/.MCP.json"]
    assert sensitive_paths(iter(["a/.claude"])) == ["a/.claude"]


# ---- ledger verify ----------------------------------------------------------


def _ledger(bridge: Path, plan_id: str = "demo") -> Path:
    d = bridge / "reports" / plan_id
    d.mkdir(parents=True)
    lg = Ledger(d / "ledger.jsonl", "9" * 64)
    for t in ("open", "decision", "close"):
        lg.append(t, text=t)
    return d / "ledger.jsonl"


def test_ledger_verify_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    _ledger(tmp_path)
    monkeypatch.setattr(cli, "BRIDGE", tmp_path)
    assert cli.main(["ledger", "verify", "demo"]) == 0
    assert capsys.readouterr().out.strip() == "OK 3"


def test_ledger_verify_broken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    f = _ledger(tmp_path)
    f.write_bytes(f.read_bytes().replace(b'"text":"decision"', b'"text":"forged!!"'))
    monkeypatch.setattr(cli, "BRIDGE", tmp_path)
    assert cli.main(["ledger", "verify", "demo"]) == 1
    assert "LEDGER_CORRUPT" in capsys.readouterr().out


@pytest.mark.parametrize("content", [b"", b"not json\n", b'{"prev_sha256": "zz"}\n'])
def test_ledger_bad_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, content: bytes) -> None:
    f = _ledger(tmp_path)
    f.write_bytes(content)
    monkeypatch.setattr(cli, "BRIDGE", tmp_path)
    assert cli.main(["ledger", "verify", "demo"]) == 1
    assert "LEDGER_CORRUPT" in capsys.readouterr().out


def test_ledger_bad_id_and_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(cli, "BRIDGE", tmp_path)
    assert cli.main(["ledger", "verify", "../x"]) == 1
    assert capsys.readouterr().out.strip() == "BAD_ID"
    assert cli.main(["ledger", "verify", "demo"]) == 1
    assert capsys.readouterr().out.strip() == "LEDGER_MISSING"


def test_main_status_reads_module_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(cli, "BRIDGE", tmp_path)
    assert cli.main(["status"]) == 0
    assert "NO_PLANS_DIR" in capsys.readouterr().out


def test_main_approve_not_human(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(cli, "BRIDGE", tmp_path / "missing")
    assert cli.main(["approve", "a" * 64]) == 2
    assert "NOT_HUMAN" in capsys.readouterr().out


def test_no_bridge_option() -> None:
    with pytest.raises(SystemExit):
        cli.main(["--bridge", "/tmp", "status"])


# ---- structure --------------------------------------------------------------


def test_write_grant_only_referenced_by_grants_and_cli() -> None:
    hits = {
        p.name
        for p in (ROOT / "flow_engine").rglob("*.py")
        if "write_grant" in p.read_text(encoding="utf-8")
    }
    assert hits == {"grants.py", "cli.py"}
    ps = (ROOT / "flow_engine/agentbridge/plan_submit.py").read_text(encoding="utf-8")
    assert not re.search(r"agentbridge(\.| import )(grants|cli)", ps) and "import grants" not in ps
    for f in (ROOT / "flow_engine/agentbridge").glob("*.py"):
        assert "flow_engine.flowexec" not in f.read_text(encoding="utf-8")




def test_tty_rechecked_at_write_time(tmp_path: Path) -> None:
    bridge, sha, p = setup(tmp_path)
    n = [0]

    def once() -> bool:
        n[0] += 1
        return n[0] == 1

    out: List[str] = []
    rc = approve(
        sha, bridge=bridge, now=1000.0, confirm=lambda s: sha[:12],
        show=out.append, policy=p, tty_ok=once,
    )  # fmt: skip
    assert rc != 0 and _grants(bridge) == [] and n[0] >= 2
    assert not any(x.startswith("GRANTED") for x in out)
