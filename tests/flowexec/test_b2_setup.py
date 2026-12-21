"""B2-T7 deploy/b2 setup/undo tests. Test mode only (B2_ROOT), never root, never sudo."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

import pytest

REPO = Path(__file__).resolve().parents[2]
PY311 = "/usr/bin/python3.11"
DEFAULT_STEPS = [
    "install",
    "bridge",
    "claude",
    "unit",
    "cli",
    "mcp",
    "repos",
    "probes",
    "start",
]
B1_RUN = b"#!/bin/sh\n# b1 run.sh\n"
ORIG_MCP = b'{"mcpServers": {}, "keep": 1}'

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or not os.path.exists(PY311) or os.geteuid() == 0,
    reason="needs bash, /usr/bin/python3.11 and a non-root user",
)


class Box:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.S = tmp / "S"
        self.R = tmp / "root"
        shutil.copytree(
            REPO / "flow_engine", self.S / "flow_engine",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )  # fmt: skip
        shutil.copytree(REPO / "deploy" / "b2", self.S / "deploy" / "b2")
        probes = self.S / "deploy" / "b2" / "probes"
        probes.mkdir(exist_ok=True)
        for n in ("run.sh", "lib2.sh", "p14.sh"):
            (probes / n).write_text("#!/bin/sh\n# b2 %s\n" % n)
        (self.R / "opt" / "claude-code").mkdir(parents=True)
        (self.R / "opt" / "claude-code" / "claude").write_bytes(b"\x7fELFfake")
        for d in (self.R / "opt", self.R / "opt" / "claude-code"):
            d.chmod(0o755)  # fixture dirs follow the pytest umask otherwise
        (self.R / "opt" / "claude-code" / "claude").chmod(0o755)
        mcp = self.R / "etc" / "agent-claude-code" / "managed-mcp.json"
        mcp.parent.mkdir(parents=True)
        mcp.write_bytes(ORIG_MCP)
        pdir = self.R / "var" / "lib" / "agent-bridge" / "probes"
        pdir.mkdir(parents=True)
        (pdir / "run.sh").write_bytes(B1_RUN)
        self.home = tmp / "home"
        self.home.mkdir()

    def script(self, name: str) -> str:
        return str(self.S / "deploy" / "b2" / name)

    def env(self, **extra: str) -> Dict[str, str]:
        e = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "B2_ROOT": str(self.R),
            "B2_ASSUME_YES": "1",
        }
        e.update(extra)
        return {k: v for k, v in e.items() if v != "UNSET"}

    def run(
        self, name: str, *args: str, env: Optional[Dict[str, str]] = None
    ) -> "subprocess.CompletedProcess[str]":
        p = subprocess.run(
            ["bash", self.script(name), *args],
            env=self.env() if env is None else env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            start_new_session=True,  # no controlling tty: /dev/tty cannot be read
        )  # fmt: skip
        # G15 diff dirs live in the system temp dir (the script unsets TMPDIR)
        for m in re.finditer(r"(/\S+?)/[\w.-]+\.diff", p.stdout):
            d = Path(m.group(1))
            if d.parent == Path(tempfile.gettempdir()) and d.name.startswith("tmp."):
                shutil.rmtree(d, ignore_errors=True)
        return p

    def apply(
        self, name: str = "b2_setup.sh", *args: str
    ) -> "subprocess.CompletedProcess[str]":
        p = self.run(name, "--apply", *args)
        assert p.returncode == 0, p.stdout + p.stderr
        return p

    def files(self) -> List[str]:
        return sorted(
            str(p.relative_to(self.R)) for p in self.R.rglob("*")
        )  # fmt: skip

    def mcp(self) -> Dict[str, object]:
        p = self.R / "etc" / "agent-claude-code" / "managed-mcp.json"
        d: Dict[str, object] = json.loads(p.read_text())
        return d


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_bash_syntax() -> None:
    for n in ("b2_setup.sh", "b2_undo.sh", "lib.sh"):
        p = subprocess.run(
            ["bash", "-n", str(REPO / "deploy" / "b2" / n)],
            capture_output=True, text=True,
        )  # fmt: skip
        assert p.returncode == 0 and p.stdout == "" and p.stderr == "", n


def test_default_is_dry_run(box: Box) -> None:
    before = box.files()
    p = box.run("b2_setup.sh")
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines()[0] == "mode: dry-run"
    for s in DEFAULT_STEPS:
        assert "== step %s ==" % s in p.stdout
        assert re.search(r"^would: %s: " % s, p.stdout, re.MULTILINE), s
    assert "== step listen-start ==" not in p.stdout
    assert box.files() == before


def test_undo_dry_run(box: Box) -> None:
    p = box.run("b2_undo.sh", "--dry-run")
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines()[0] == "mode: dry-run"
    box.apply()
    before = box.files()
    p = box.run("b2_undo.sh", "--dry-run")
    assert p.returncode == 0, p.stderr
    assert re.search(r"^would: ", p.stdout, re.MULTILINE)
    assert box.files() == before


def test_one_rollback_heading() -> None:
    for n in ("b2_setup.sh", "b2_undo.sh"):
        text = (REPO / "deploy" / "b2" / n).read_text()
        assert text.count("## Rollback") == 1, n


def new_files_in_tmp() -> "set[str]":
    root = Path(tempfile.gettempdir())
    return {str(p) for p in root.glob("tmp.*/*.new")}


def test_second_apply_is_quiet(box: Box) -> None:
    before = new_files_in_tmp()
    box.apply()
    p = box.apply()
    assert new_files_in_tmp() <= before  # no *.new left behind (review r1)
    odd = [x for x in p.stdout.splitlines() if not re.match(r"(ok:|mode:|== step)", x)]
    assert odd == []
    assert "do:" not in p.stdout


def test_markers_and_listen_start(box: Box) -> None:
    box.apply()
    m = box.R / "run" / "systemctl"
    assert (m / "enable-flowexec").exists() and (m / "start-flowexec").exists()
    assert (m / "daemon-reload").exists()
    assert not (m / "enable-flowexec-listen").exists()
    p = box.run("b2_setup.sh", "--apply", "--only", "listen-start")
    assert p.returncode == 0, p.stderr
    assert (m / "enable-flowexec-listen").exists()


def test_usage_errors(box: Box) -> None:
    for args in (["--only", "x"], ["--mcp-mode", "other"], ["--bogus"], ["--only"],
                 ["--mcp-mode"]):  # fmt: skip
        for s in ("b2_setup.sh", "b2_undo.sh"):
            p = box.run(s, *args)
            assert p.returncode == 2, (s, args, p.stderr)
            assert "usage" in p.stderr or "unknown step" in p.stderr
    assert box.run("b2_undo.sh", "--mcp-mode", "nested").returncode == 0


def test_no_root_without_b2_root_refuses(box: Box) -> None:
    before = box.files()
    for assume in (None, "1"):
        env = box.env(B2_ROOT="UNSET", B2_ASSUME_YES=assume or "UNSET")
        for s in ("b2_setup.sh", "b2_undo.sh"):
            p = box.run(s, "--apply", env=env)
            assert p.returncode == 2, p.stderr
            assert "error:" in p.stderr
    assert box.run("b2_setup.sh", env=box.env(B2_ROOT="UNSET")).returncode == 2
    assert box.files() == before


def test_unit_diff_shown_before_install(box: Box) -> None:
    out = box.apply().stdout
    for unit in ("flowexec.service", "flowexec-listen.service"):
        shown = out.index("%s.diff" % unit)
        plus = out.index("+User=flowexec", shown)
        inst = re.search(r"^do: unit: install .*/etc/systemd/system/%s$" % re.escape(unit),
                         out, re.MULTILINE)  # fmt: skip
        assert inst is not None, unit
        assert shown < plus < inst.start(), unit


def test_unit_contents() -> None:
    b2 = REPO / "deploy" / "b2"
    rw = (
        "ReadWritePaths=/var/lib/flowexec /var/lib/agent-bridge/reports "
        "/var/lib/agent-bridge/checkouts /var/lib/agent-bridge/staging"
    )
    py = "/usr/bin/python3.11 -s -P -m "
    want = {
        "flowexec.service": "ExecStart=" + py + "flow_engine.flowexec.runner",
        "flowexec-listen.service": "ExecStart=" + py + "flow_engine listen",
    }
    for name, start in want.items():
        text = (b2 / name).read_text()
        assert not re.search(r"[{}]", text)
        lines = text.splitlines()
        for line in ("User=flowexec", "Group=flowexec", "Type=simple", "NoNewPrivileges=yes",
                     "ProtectHome=yes", "ProtectSystem=strict", rw,
                     "Environment=PYTHONPATH=/opt/flowexec/close_workflow",
                     "Environment=FLOW_MCP_URL=", start, "WantedBy=multi-user.target"):  # fmt: skip
            assert line in lines, (name, line)
        assert ("Environment=FLOW_HOME=/var/lib/flowexec/cw" in lines) == (
            "listen" in name
        )
        assert sum(1 for x in lines if x.startswith("ExecStart=")) == 1


def test_modes_and_layout(box: Box) -> None:
    box.apply()
    opt = box.R / "opt"
    for p in [opt, *opt.rglob("*")]:
        assert stat.S_IMODE(p.lstat().st_mode) & 0o022 == 0, p
    assert not (opt / "agent-bridge" / "flow_engine" / "__init__.py").exists()
    assert (
        opt / "agent-bridge" / "flow_engine" / "agentbridge" / "plan_submit.py"
    ).is_file()
    assert (
        opt / "flowexec" / "close_workflow" / "flow_engine" / "__init__.py"
    ).is_file()
    assert (opt / "flowexec" / "claude" / "claude").read_bytes() == b"\x7fELFfake"
    cli = box.R / "usr" / "local" / "bin" / "agent-bridge"
    assert stat.S_IMODE(cli.stat().st_mode) == 0o755
    assert cli.read_text().startswith("#!/bin/sh\n")
    assert not list(opt.rglob("*.pyc")) and not list(opt.rglob("__pycache__"))


def test_stale_files_removed(box: Box) -> None:
    box.apply()
    stale = (
        box.R / "opt" / "flowexec" / "close_workflow" / "flow_engine" / "old_stale.py"
    )
    stale.write_text("x = 1\n")
    box.apply()
    assert not stale.exists()


def test_symlink_in_source_refused(box: Box) -> None:
    os.symlink("/etc/passwd", box.S / "flow_engine" / "evil.py")
    p = box.run("b2_setup.sh", "--apply")
    assert p.returncode != 0
    assert not (box.R / "opt" / "flowexec").exists()


def test_installed_bridge_runs(box: Box) -> None:
    box.apply()
    p = subprocess.run(
        [PY311, "-s", "-P", "-m", "flow_engine.agentbridge.plan_submit",
         "--print-entry", "plain"],
        env={"PYTHONPATH": str(box.R / "opt" / "agent-bridge"), "PATH": "/usr/bin:/bin"},
        cwd="/", capture_output=True, text=True,
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["command"] == PY311


def entry(mode: str) -> Dict[str, object]:
    p = subprocess.run(
        [PY311, "-s", "-P", "-m", "flow_engine.agentbridge.plan_submit", "--print-entry", mode],
        env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        cwd="/", capture_output=True, text=True, check=True,
    )  # fmt: skip
    e: Dict[str, object] = json.loads(p.stdout)
    return e


def test_mcp_merge_and_backup(box: Box) -> None:
    box.apply()
    d = box.mcp()
    servers = d["mcpServers"]
    assert isinstance(servers, dict) and servers["agent-bridge"] == entry("plain")
    assert d["keep"] == 1
    bak = box.R / "etc" / "agent-claude-code" / "managed-mcp.json.b2bak"
    assert bak.read_bytes() == ORIG_MCP
    p = box.apply("b2_setup.sh", "--mcp-mode", "nested", "--only", "mcp")
    assert "managed-mcp.json.diff" in p.stdout and "bwrap" in p.stdout
    servers = box.mcp()["mcpServers"]
    assert isinstance(servers, dict) and servers["agent-bridge"]["command"] == "bwrap"
    assert bak.read_bytes() == ORIG_MCP  # backed up once only


def test_mcp_missing_source_dies(box: Box) -> None:
    (box.R / "etc" / "agent-claude-code" / "managed-mcp.json").unlink()
    p = box.run("b2_setup.sh", "--only", "mcp")
    assert p.returncode != 0


def test_g15_refusal_without_confirmation(box: Box) -> None:
    p = box.run("b2_setup.sh", "--apply", env=box.env(B2_ASSUME_YES="UNSET"))
    assert p.returncode == 3, p.stdout + p.stderr
    assert not (box.R / "etc" / "systemd" / "system" / "flowexec.service").exists()
    assert not (box.R / "etc" / "agent-claude-code" / "managed-mcp.json.b2bak").exists()
    p = box.run("b2_setup.sh", "--apply", env=box.env(B2_ASSUME_YES="no"))
    assert p.returncode == 3


def test_assume_yes_ignored_without_root_var(box: Box) -> None:
    # without B2_ROOT the guards refuse first; the variable alone never confirms anything
    p = box.run("b2_setup.sh", "--apply", env=box.env(B2_ROOT="UNSET"))
    assert p.returncode == 2


def test_repos_list(box: Box) -> None:
    box.apply()
    rl = box.R / "etc" / "flowexec" / "repos.list"
    assert rl.read_bytes() == b"Agent_system\nClose_workflow\n"
    assert stat.S_IMODE(rl.stat().st_mode) == 0o644
    box.apply("b2_undo.sh")
    assert not rl.exists()
    box.apply()
    rl.write_text("Agent_system\nClose_workflow\nExtra\n")
    box.apply()
    assert rl.read_text().endswith("Extra\n")
    p = box.apply("b2_undo.sh")
    assert rl.exists()
    assert re.search(r"^keep: .*repos\.list \(changed\)$", p.stdout, re.MULTILINE)


def test_probes_backup_and_restore(box: Box) -> None:
    box.apply()
    pdir = box.R / "var" / "lib" / "agent-bridge" / "probes"
    for n in ("run.sh", "lib2.sh", "p14.sh"):
        assert stat.S_IMODE((pdir / n).stat().st_mode) == 0o755
        assert b"# b2 " in (pdir / n).read_bytes()
    assert (pdir / "run.sh.b2bak").read_bytes() == B1_RUN
    box.apply()
    assert (
        pdir / "run.sh.b2bak"
    ).read_bytes() == B1_RUN  # backup is kept, not replaced
    box.apply("b2_undo.sh")
    assert (pdir / "run.sh").read_bytes() == B1_RUN
    assert not (pdir / "run.sh.b2bak").exists()
    assert not (pdir / "p14.sh").exists() and not (pdir / "lib2.sh").exists()


def test_probes_missing_run_sh_dies(box: Box) -> None:
    (box.S / "deploy" / "b2" / "probes" / "run.sh").unlink()
    for args in ([], ["--apply"]):
        assert box.run("b2_setup.sh", "--only", "probes", *args).returncode != 0


def test_undo_restores_everything(box: Box) -> None:
    box.apply()
    box.run("b2_setup.sh", "--apply", "--only", "listen-start")
    p = box.apply("b2_undo.sh")
    assert "== step listen-start ==" in p.stdout
    R = box.R
    for gone in ("opt/flowexec", "opt/agent-bridge", "etc/systemd/system/flowexec.service",
                 "etc/systemd/system/flowexec-listen.service",
                 "usr/local/bin/agent-bridge", "etc/agent-claude-code/managed-mcp.json.b2bak"):  # fmt: skip
        assert not (R / gone).exists(), gone
    assert not list((R / "run" / "systemctl").glob("enable-*"))
    assert not list((R / "run" / "systemctl").glob("start-*"))
    assert (R / "etc/agent-claude-code/managed-mcp.json").read_bytes() == ORIG_MCP
    assert (R / "opt/claude-code/claude").exists()
    again = box.apply("b2_undo.sh")
    assert "do:" not in again.stdout


def test_root_guard_present() -> None:
    lib = (REPO / "deploy" / "b2" / "lib.sh").read_text()
    assert re.search(r"B2_ROOT.*EUID|EUID.*B2_ROOT", lib)
    assert "never runs as root" in lib
