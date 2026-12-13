import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from flow_engine import agents, engine, gate, sandbox

HERE = Path(__file__).parent
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries and bwrap are POSIX only")


def _real_bwrap_usable():
    """True when the REAL bwrap binary can create a sandbox here. The autouse fixture
    fakes which/_probe, so this check bypasses them and runs the real probe itself."""
    import shutil as _shutil
    import subprocess as _sp
    exe = _shutil.which("bwrap")
    if not exe:
        return False
    try:
        p = _sp.run([exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
                    capture_output=True, timeout=10)
        return p.returncode == 0
    except (OSError, _sp.TimeoutExpired):
        return False


@pytest.fixture(autouse=True)
def pin_bwrap_backend(monkeypatch):
    """These tests assert the bwrap flag construction. Pin the backend so they run on every
    host, even where user namespaces are blocked and the real bwrap probe would fail.
    Tests that need a REAL sandbox check `_real_bwrap_usable()` and skip when it is False."""
    real_probe = sandbox._probe
    real_probe.cache_clear()
    monkeypatch.setenv("FLOW_SANDBOX", "bwrap")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(sandbox, "_probe", lambda want, os_name, exe_path, image=None: "bwrap")
    yield
    real_probe.cache_clear()


def launcher(d, script):
    w = Path(d) / (Path(script).stem + ".sh")
    w.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    w.chmod(w.stat().st_mode | stat.S_IEXEC)
    return str(w)


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("FLOW_CLAUDE", launcher(tmp_path, str(HERE / "fake_claude.py")))
    monkeypatch.setenv("FAKE_PLAN", "/dev/null")
    monkeypatch.setenv("FAKE_STEPS", str(tmp_path / "steps.json"))
    monkeypatch.setenv("FLOW_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.delenv("FLOW_BACKENDS", raising=False)
    (tmp_path / "steps.json").write_text("{}")
    return tmp_path


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    """engine.log goes to a temp file, never the repo's logs/ dir."""
    p = tmp_path / "logs" / "flow_engine.log"
    monkeypatch.setattr(engine, "LOGS", p.parent)
    monkeypatch.setattr(engine, "LOG", p)
    monkeypatch.setattr(sandbox, "_warned", False)
    return p


def pair(args, flag, path):
    """True when args contains `flag path path` (bwrap binds take the same path twice)."""
    return any(args[i:i + 3] == [flag, path, path] for i in range(len(args) - 2))


def test_wrap_binds_worktree_writable_root_read_only_and_not_plans(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    plans = tmp_path / "repo" / "plans" / "p1"
    wt = plans / "wt" / "s1"
    wt.mkdir(parents=True)

    cmd = sandbox.wrap(["claude", "-p"], str(wt))

    assert cmd[0] == "bwrap"
    assert pair(cmd, "--bind", str(wt.resolve()))  # the worktree is the writable project path
    assert cmd[cmd.index("--ro-bind") + 1:cmd.index("--ro-bind") + 3] == ["/", "/"]  # everything else read-only
    assert pair(cmd, "--bind", "/tmp")
    assert pair(cmd, "--bind", str(home / ".claude")) and pair(cmd, "--bind", str(home / ".claude.json"))
    assert not any(cmd[i] == "--bind" and cmd[i + 1] in (str(plans), str(plans.parent), str(plans.parent.parent)) for i in range(len(cmd) - 1))
    assert "--die-with-parent" in cmd
    assert cmd[cmd.index("--") + 1:] == ["claude", "-p"]


def test_wrap_skips_claude_config_that_does_not_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    cmd = sandbox.wrap(["x"], str(wt))
    assert [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "--bind"] == ["/tmp", str(wt.resolve())]


def test_run_claude_wraps_command_when_bwrap_available(fakes, monkeypatch):
    seen = {}

    def fake_run(cmd, o, stdin=None, env=None):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"type": "result", "result": "ok", "usage": {}}), "")

    monkeypatch.setattr(sandbox, "available", lambda: "bwrap")
    monkeypatch.setattr(agents, "_run", fake_run)
    wt = fakes / "wt"
    wt.mkdir()
    res = agents.run_claude("haiku", "hi", agents.Opts(str(wt), agents.WRITE_TOOLS))
    assert res.ok
    assert seen["cmd"][0] == "bwrap"
    assert seen["cmd"][seen["cmd"].index("--") + 1] == agents.claude_bin()  # the real command sits behind the sandbox flags


def test_no_sandbox_logs_one_warning_and_fake_claude_still_runs(fakes, log_file, monkeypatch):
    # Patch both seams: wrap() asks available(), warn_no_sandbox() logs doctor(), which reads the cached
    # status(). Patching only one left the test host-dependent: on a runner where bwrap really works the
    # call stayed wrapped and the warning said "sandbox bwrap is available".
    monkeypatch.setattr(sandbox, "status", lambda: sandbox.SandboxStatus(None, "missing-binary"))
    monkeypatch.setattr(sandbox, "available", lambda: None)
    wt = fakes / "wt"
    wt.mkdir()
    res, _, _ = agents.call(["claude:haiku"], "planning agent hello", agents.Opts(str(wt)), [])
    res2, _, _ = agents.call(["claude:haiku"], "planning agent hello", agents.Opts(str(wt)), [])

    assert res.ok and res2.ok
    lines = [json.loads(line) for line in log_file.read_text().splitlines()]
    warnings = [line for line in lines if line["event"] == "sandbox"]
    assert len(warnings) == 1
    assert "escaping_paths" in warnings[0]["message"]
    assert len([c for c in (fakes / "calls.log").read_text().splitlines() if c.startswith("claude")]) == 2


def test_real_bwrap_allows_worktree_write_and_blocks_parent_write(tmp_path):
    if not _real_bwrap_usable():
        pytest.skip("bwrap cannot create a sandbox here (user namespaces blocked?)")
    # /tmp is writable inside the sandbox by design, so the probe tree lives in /var/tmp to test the plans dir
    root = Path(tempfile.mkdtemp(prefix="flow-sandbox-", dir="/var/tmp"))
    try:
        wt = root / "plans" / "p1" / "wt" / "s1"
        wt.mkdir(parents=True)
        inside, outside = wt / "inside.txt", root / "plans" / "outside.txt"
        script = f"echo ok > {inside} && echo bad > {outside}"  # the second write must fail
        p = subprocess.run(sandbox.wrap(["sh", "-c", script], str(wt)), cwd=str(wt), capture_output=True, text=True)

        assert inside.read_text().strip() == "ok"
        assert not outside.exists()
        assert p.returncode != 0

        ok = subprocess.run(sandbox.wrap(["sh", "-c", f"echo ok > {inside}.2"], str(wt)), cwd=str(wt), capture_output=True, text=True)
        assert ok.returncode == 0 and Path(f"{inside}.2").exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_wrap_hides_secret_dir_and_engine_env_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    (root / ".env").write_text("TOKEN=abc")
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "ROOT", root)

    cmd = sandbox.wrap(["x"], str(wt))

    assert any(cmd[i:i + 2] == ["--tmpfs", str(home / ".ssh")] for i in range(len(cmd) - 1))
    assert any(cmd[i:i + 3] == ["--ro-bind", "/dev/null", str(root / ".env")] for i in range(len(cmd) - 2))


def test_wrap_skips_secret_paths_that_do_not_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    root = tmp_path / "empty-root"
    root.mkdir()
    monkeypatch.setattr(engine, "ROOT", root)
    wt = tmp_path / "wt"
    wt.mkdir()

    cmd = sandbox.wrap(["x"], str(wt))

    assert "--tmpfs" not in cmd and "/dev/null" not in cmd


@pytest.mark.parametrize("rel", sandbox.SECRET_DIRS + sandbox.SECRET_FILES)
def test_wrap_hides_each_listed_secret_path(rel, tmp_path, monkeypatch):
    home = tmp_path / "home"
    path = home / rel
    if rel in sandbox.SECRET_DIRS:
        path.mkdir(parents=True)
        want = ["--tmpfs", str(path)]
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret")
        want = ["--ro-bind", "/dev/null", str(path)]
    root = tmp_path / "root"
    root.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "ROOT", root)

    cmd = sandbox.wrap(["x"], str(wt))

    assert any(cmd[i:i + len(want)] == want for i in range(len(cmd)))


def test_wrap_does_not_hide_secret_paths_inside_the_worktree(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    (wt / ".ssh").mkdir(parents=True)
    (wt / ".env").write_text("TOKEN=abc")
    monkeypatch.setenv("HOME", str(wt))
    monkeypatch.setattr(engine, "ROOT", wt)

    cmd = sandbox.wrap(["x"], str(wt))

    assert str(wt / ".ssh") not in cmd and str(wt / ".env") not in cmd


def test_real_bwrap_hides_engine_env_file(monkeypatch):
    if not _real_bwrap_usable():
        pytest.skip("bwrap cannot create a sandbox here (user namespaces blocked?)")
    # /tmp is writable inside the sandbox by design, so the probe tree lives in /var/tmp
    root = Path(tempfile.mkdtemp(prefix="flow-sandbox-", dir="/var/tmp"))
    try:
        wt = root / "plans" / "p1" / "wt" / "s1"
        wt.mkdir(parents=True)
        (root / ".env").write_text("VISIBLE_MARK=1")
        monkeypatch.setattr(engine, "ROOT", root)

        # bwrap mounts binds nodev, so /dev/null over the file reads as "Permission denied" (another bwrap may read it as empty)
        p = subprocess.run(sandbox.wrap(["sh", "-c", 'echo started; cat "$1"', "sh", str(root / ".env")], str(wt)), cwd=str(wt), capture_output=True, text=True)

        assert "started" in p.stdout, p.stderr  # the sandbox really ran: a bwrap that failed to start prints nothing either
        assert "VISIBLE_MARK" not in p.stdout
        assert "VISIBLE_MARK" in (root / ".env").read_text()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_no_signing_binds_copy_with_signing_off_over_global_gitconfig(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    original = "[commit]\n\tgpgsign = true\n"
    (home / ".gitconfig").write_text(original)
    root = tmp_path / "root"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "ROOT", root)
    wt = tmp_path / "wt"
    wt.mkdir()

    flags = sandbox._no_signing(str(wt))

    assert flags[0] == "--ro-bind" and flags[2] == str(home / ".gitconfig")
    assert Path(flags[1]).parent == root / "logs" and Path(flags[1]).name.startswith("sandbox-gitconfig-")
    copy = Path(flags[1])
    text = copy.read_text()
    assert text.startswith(original)
    assert text.endswith("\n[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n")
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600


def test_no_signing_binds_xdg_config_when_only_that_exists(tmp_path, monkeypatch):
    home = tmp_path / "home"
    xdg = home / ".config" / "git" / "config"
    xdg.parent.mkdir(parents=True)
    xdg.write_text("[user]\n\tname = x\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "ROOT", tmp_path / "root")
    wt = tmp_path / "wt"
    wt.mkdir()

    flags = sandbox._no_signing(str(wt))

    assert flags[0] == "--ro-bind" and flags[2] == str(xdg)


def test_no_signing_returns_nothing_without_a_git_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setattr(engine, "ROOT", tmp_path / "root")
    wt = tmp_path / "wt"
    wt.mkdir()

    assert sandbox._no_signing(str(wt)) == []


def test_real_bwrap_signed_commit_works_only_with_signing_off(tmp_path, monkeypatch):
    if not _real_bwrap_usable():
        pytest.skip("bwrap cannot create a sandbox here (user namespaces blocked?)")
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    key = home / ".ssh" / "key.pub"
    key.write_text("ssh-ed25519 AAAA test")
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n"
        "[commit]\n\tgpgsign = true\n[gpg]\n\tformat = ssh\n"
        f"[user]\n\tsigningkey = {key}\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "ROOT", tmp_path / "root")
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}

    def fresh_repo(name):
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("a")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        return repo

    repo = fresh_repo("signed")
    ok = subprocess.run(sandbox.wrap(["git", "-C", str(repo), "commit", "-qm", "x"], str(repo)), env=env, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr

    monkeypatch.setattr(sandbox, "_no_signing", lambda wd: [])
    repo2 = fresh_repo("unsigned")
    bad = subprocess.run(sandbox.wrap(["git", "-C", str(repo2), "commit", "-qm", "x"], str(repo2)), env=env, capture_output=True, text=True)
    assert bad.returncode != 0


def _signing_home(tmp_path, monkeypatch, data=b"[commit]\n\tgpgsign = true\n"):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_bytes(data)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "ROOT", tmp_path / "root")
    wt = tmp_path / "wt"
    wt.mkdir()
    return home, wt


def test_no_signing_copies_a_config_that_is_not_utf8_byte_for_byte(tmp_path, monkeypatch):
    data = b"[user]\n\tname = J\xf6rg\n[commit]\n\tgpgsign = true\n"  # Latin-1, not valid UTF-8
    home, wt = _signing_home(tmp_path, monkeypatch, data)
    flags = sandbox._no_signing(str(wt))
    assert flags[0] == "--ro-bind" and flags[2] == str(home / ".gitconfig")
    assert Path(flags[1]).read_bytes() == data + b"\n[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n"


def test_wrap_binds_the_no_signing_copy_over_the_global_config(tmp_path, monkeypatch):
    home, wt = _signing_home(tmp_path, monkeypatch)
    cmd = sandbox.wrap(["true"], str(wt))
    i = cmd.index(str(home / ".gitconfig"))
    assert cmd[i - 2] == "--ro-bind" and Path(cmd[i - 1]).name.startswith("sandbox-gitconfig-")
    assert cmd.index("--die-with-parent") > i


def test_no_signing_skips_a_config_inside_the_worktree(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".gitconfig").write_text("[commit]\n\tgpgsign = true\n")
    monkeypatch.setenv("HOME", str(wt))
    monkeypatch.setattr(engine, "ROOT", tmp_path / "root")
    assert sandbox._no_signing(str(wt)) == []


def test_no_signing_returns_nothing_when_the_copy_cannot_be_written(tmp_path, monkeypatch):
    home, wt = _signing_home(tmp_path, monkeypatch)
    root = tmp_path / "root-is-a-file"
    root.write_text("x")
    monkeypatch.setattr(engine, "ROOT", root)
    assert sandbox._no_signing(str(wt)) == []


def test_no_signing_from_parallel_threads_gives_one_complete_copy(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    home, wt = _signing_home(tmp_path, monkeypatch)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: sandbox._no_signing(str(wt)), range(16)))
    assert all(r == results[0] for r in results) and results[0][0] == "--ro-bind"
    copy = Path(results[0][1])
    assert copy.read_bytes().endswith(b"[tag]\n\tgpgsign = false\n")
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert [p.name for p in copy.parent.iterdir()] == [copy.name]  # no temp file left behind


# --- explicit sandbox status: a silent None is what the audit called out, so the reason must be nameable ---------------

@pytest.fixture
def fresh_status(monkeypatch):
    """status() is cached for the process; a test that fakes the probe must clear it."""
    monkeypatch.setattr(sandbox, "_probe_uncached", lambda: sandbox.SandboxStatus(None, "missing-binary"))
    sandbox._clear_status_cache()
    yield
    sandbox._clear_status_cache()


def test_status_ok_makes_doctor_pass(fresh_status, monkeypatch):
    monkeypatch.setattr(sandbox, "_probe_uncached", lambda: sandbox.SandboxStatus("bwrap", "ok"))
    sandbox._clear_status_cache()
    st = sandbox.status()
    assert st.available and st.kind == "bwrap" and st.reason == "ok"
    assert sandbox.available() == "bwrap"  # the old string API still holds
    doc = sandbox.doctor()
    assert doc["ok"] is True and doc["sandbox"] == "bwrap"


def test_status_names_a_missing_bwrap_binary(fresh_status):
    st = sandbox.status()
    assert not st.available and st.reason == "missing-binary"
    doc = sandbox.doctor()
    assert doc["ok"] is False and "bwrap" in doc["message"]


def test_status_names_blocked_user_namespaces_and_the_escape_hatch(fresh_status, monkeypatch):
    monkeypatch.setattr(sandbox, "_probe_uncached", lambda: sandbox.SandboxStatus(None, "userns-blocked"))
    monkeypatch.setattr(sandbox, "_probe", lambda want, os_name, exe_path, image=None: None)  # backend probe: no sandbox, the gate must not try to wrap
    sandbox._clear_status_cache()
    doc = sandbox.doctor()
    assert doc["ok"] is False and doc["reason"] == "userns-blocked"
    assert "user namespace" in doc["message"].lower()
    assert "FLOW_GATE_SANDBOX=0" in doc["message"]


def test_status_names_windows(fresh_status, monkeypatch):
    monkeypatch.setattr(sandbox, "_probe_uncached", lambda: sandbox.SandboxStatus(None, "windows"))
    sandbox._clear_status_cache()
    doc = sandbox.doctor()
    assert doc["ok"] is False and doc["reason"] == "windows"


def test_warn_no_sandbox_uses_the_reason_in_the_log(fakes, log_file, monkeypatch):
    monkeypatch.setattr(sandbox, "_probe_uncached", lambda: sandbox.SandboxStatus(None, "userns-blocked"))
    monkeypatch.setattr(sandbox, "_probe", lambda want, os_name, exe_path, image=None: None)  # backend probe: no sandbox, the gate must not try to wrap
    sandbox._clear_status_cache()
    sandbox.warn_no_sandbox()
    lines = [json.loads(line) for line in log_file.read_text().splitlines()]
    warn = [line for line in lines if line["event"] == "sandbox"][0]
    assert warn["reason"] == "userns-blocked"
    assert "FLOW_GATE_SANDBOX=0" in warn["message"]


def test_gates_require_a_sandbox_only_when_asked(tmp_path, monkeypatch):
    import subprocess as sp
    root = tmp_path / "repo"
    root.mkdir()
    sp.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "a.py").write_text("A = 1\n")
    sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], cwd=root, check=True)
    sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], cwd=root, check=True)
    monkeypatch.setattr(sandbox, "_probe_uncached", lambda: sandbox.SandboxStatus(None, "userns-blocked"))
    monkeypatch.setattr(sandbox, "_probe", lambda want, os_name, exe_path, image=None: None)  # backend probe: no sandbox, the gate must not try to wrap
    sandbox._clear_status_cache()

    # the autouse fixture patches shutil.which globally ("/bin/<name>"), which would make the
    # secrets gate run a gitleaks binary this host does not have: un-lie about gitleaks only.
    real_which = sandbox.shutil.which
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None if name == "gitleaks" else real_which(name))
    monkeypatch.delenv("FLOW_SANDBOX_REQUIRED", raising=False)
    assert gate.run_gates(str(root))["ok"] is True  # default: warn, do not block a host without bwrap

    monkeypatch.setenv("FLOW_SANDBOX_REQUIRED", "1")
    out = gate.run_gates(str(root))
    assert out["ok"] is False and out["gates"]["sandbox"]["ok"] is False
    assert "FLOW_GATE_SANDBOX=0" in out["gates"]["sandbox"]["findings"][0]


def test_nonet_adds_unshare_net_only_for_the_test_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("FLOW_SANDBOX_NONET", "1")
    no_claude = sandbox.wrap(["bash", "accept.sh"], str(wt), claude=False)
    assert "--unshare-net" in no_claude and no_claude.index("--unshare-net") < no_claude.index("--")
    with_claude = sandbox.wrap(["claude", "-p"], str(wt))  # agents need the API: the network stays
    assert "--unshare-net" not in with_claude


def test_nonet_is_off_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.delenv("FLOW_SANDBOX_NONET", raising=False)
    assert "--unshare-net" not in sandbox.wrap(["bash", "accept.sh"], str(wt), claude=False)
    monkeypatch.setenv("FLOW_SANDBOX_NONET", "0")
    assert "--unshare-net" not in sandbox.wrap(["bash", "accept.sh"], str(wt), claude=False)


def test_limits_prefix_prlimit_flags_before_the_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("FLOW_SANDBOX_LIMITS", "cpu=60,as=2g,nproc=256,fsize=100m")
    cmd = sandbox.wrap(["bash", "accept.sh"], str(wt), claude=False)
    assert cmd[:6] == ["prlimit", "--cpu=60", "--as=2147483648", "--nproc=256", "--fsize=104857600", "--"]
    assert cmd[6] == "bwrap" and cmd[-2:] == ["bash", "accept.sh"]
    assert sandbox.wrap(["claude", "-p"], str(wt))[0] == "prlimit"


def test_limits_are_off_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.delenv("FLOW_SANDBOX_LIMITS", raising=False)
    assert sandbox.wrap(["x"], str(wt))[0] == "bwrap"


@pytest.mark.parametrize("raw", ["cpu=60,foo=1", "as=2x", "as=2.5g", "cpu=0", "cpu=-5", "cpu=60,cpu=5",
                                 "cpu=60,", "as=-1", "fsize=1.5g", "cpu=60; rm -rf /", "cpu", "as=99999999999999999999999g"])
def test_limits_reject_bad_input_with_value_error(raw, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("FLOW_SANDBOX_LIMITS", raw)
    with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
        sandbox.wrap(["x"], str(wt))


@pytest.mark.parametrize("raw", ["", "   ", "\t"])
def test_limits_set_but_blank_raises_and_unset_stays_off(raw, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("FLOW_SANDBOX_LIMITS", raw)
    with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
        sandbox.wrap(["x"], str(wt))
    monkeypatch.delenv("FLOW_SANDBOX_LIMITS")
    assert sandbox.wrap(["x"], str(wt))[0] == "bwrap"


@pytest.mark.parametrize("raw", ["cpu= 60", "cpu =60", "cpu=60\n", " cpu=60", "cpu=6 0", "cpu=60, as=2g", "as=2g\tcpu=60", "cpu=60 "])
def test_limits_reject_whitespace_inside_keys_and_values(raw):
    with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
        sandbox.limits_argv(raw)


@pytest.mark.parametrize("raw", ["cpu=²", "nproc=٣", "as=٣g", "fsize=²m"])
def test_limits_reject_non_ascii_digits_with_the_prefixed_message(raw):
    with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
        sandbox.limits_argv(raw)


def test_limits_accept_the_rlimit_maximum_and_reject_one_more():
    top = 2 ** 63 - 1
    assert sandbox.limits_argv(f"cpu={top}") == ["prlimit", f"--cpu={top}", "--"]
    assert sandbox.limits_argv(f"as={2 ** 33 - 1}g") == ["prlimit", f"--as={(2 ** 33 - 1) * 2 ** 30}", "--"]
    with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
        sandbox.limits_argv(f"cpu={top + 1}")
    with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
        sandbox.limits_argv("as=8589934592g")


def test_limits_size_suffix_is_case_insensitive_and_zero_is_rejected():
    assert sandbox.limits_argv("as=2G,fsize=512k") == ["prlimit", "--as=2147483648", "--fsize=524288", "--"]
    for raw in ("as=0g", "fsize=0", "as=0k"):
        with pytest.raises(ValueError, match="FLOW_SANDBOX_LIMITS"):
            sandbox.limits_argv(raw)


@pytest.mark.parametrize("raw", ["cpu=60 ", "cpu=60　", "cpu=60\x0b", "cpu=60\r", "as=2g "])
def test_limits_reject_unicode_whitespace_too(raw):
    with pytest.raises(ValueError, match="whitespace"):
        sandbox.limits_argv(raw)


def test_limits_set_but_prlimit_missing_raises_runtime_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("FLOW_SANDBOX_LIMITS", "cpu=60")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None if name == "prlimit" else "/bin/" + name)
    with pytest.raises(RuntimeError, match="prlimit"):
        sandbox.wrap(["x"], str(wt))
