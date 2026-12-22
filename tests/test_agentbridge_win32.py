"""Windows port of the bridge ledger/CLI. tests/agentbridge itself is Linux-only."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

ROOT = Path(__file__).resolve().parents[1]
P = "c" * 64
APPEND = (
    "import sys; from pathlib import Path; from flow_engine.agentbridge.ledger import Ledger\n"
    "for i in range(150): Ledger(Path(sys.argv[1]), 'c' * 64).append('checkpoint', text=str(i))\n"
)


def test_modules_import() -> None:
    import flow_engine.agentbridge.cli  # noqa: F401
    import flow_engine.agentbridge.ledger  # noqa: F401


def test_two_processes_append(tmp_path: Path) -> None:
    from flow_engine.agentbridge.ledger import verify

    f = tmp_path / "l.jsonl"
    ps = [subprocess.Popen([sys.executable, "-B", "-c", APPEND, str(f)], cwd=ROOT) for _ in range(2)]
    assert [p.wait(120) for p in ps] == [0, 0]
    assert verify(f, P) == 300 and b"\r" not in f.read_bytes()


@pytest.mark.parametrize("name", ["l.jsonl", "l.jsonl.lock"])
def test_symlink_refused(tmp_path: Path, name: str) -> None:
    from flow_engine.agentbridge.ledger import Ledger

    target = tmp_path / "target"
    target.write_bytes(b"")
    try:
        (tmp_path / name).symlink_to(target)
    except OSError:
        pytest.skip("no symlink privilege")
    with pytest.raises(OSError):
        Ledger(tmp_path / "l.jsonl", P).append("open")
    assert target.read_bytes() == b""


def test_junction_plans_dir_refused(tmp_path: Path) -> None:
    from flow_engine.agentbridge.cli import status

    (tmp_path / "real").mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(tmp_path / "plans"), str(tmp_path / "real")],
        check=True, capture_output=True,
    )  # fmt: skip
    assert status(tmp_path, 1.0) == "NO_PLANS_DIR"


def test_foreign_owner_refused(tmp_path: Path, monkeypatch) -> None:
    from flow_engine.agentbridge import _win32
    from flow_engine.agentbridge.ledger import Ledger

    monkeypatch.setattr(_win32, "_token_sids", lambda: [])
    with pytest.raises(PermissionError):
        Ledger(tmp_path / "l.jsonl", P).append("open")


def test_approval_gates_fail_closed(tmp_path: Path, monkeypatch) -> None:
    from flow_engine.agentbridge import cli, grants, planschema, tty

    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert tty.human_tty() is False
    with pytest.raises(OSError, match="unsupported on Windows"):
        tty._read_tty("x")
    for call in (
        lambda: grants.write_grant(P, tmp_path, 1.0, tty_ok=lambda: True),
        lambda: grants.check_grant(P, tmp_path, 1.0),
        lambda: grants.consume(P, tmp_path, 1.0),
    ):
        with pytest.raises(grants.GrantError) as e:
            call()
        assert e.value.code == "UNSUPPORTED_ON_WINDOWS"
    out: list = []
    assert cli.approve(P, bridge=tmp_path, now=1.0, show=out.append, tty_ok=lambda: True) == 2
    assert out[0].startswith("UNSUPPORTED_ON_WINDOWS") and not list(tmp_path.iterdir())
    flag = tmp_path / "flag"
    flag.write_bytes(b"")
    flag.chmod(0o444)
    try:
        assert planschema._secrets_enabled(planschema.Policy(secrets_flag=flag)) is False
    finally:
        flag.chmod(0o666)


def test_status_and_refusals(tmp_path: Path) -> None:
    from flow_engine.agentbridge.cli import status

    (tmp_path / "plans").mkdir()
    (tmp_path / "plans" / P).write_bytes(b"{}")
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "refusals.jsonl").write_bytes(b'{"ts":1,"sha":"s","code":"X"}\n')
    assert status(tmp_path, 1.0) == f"{P} REFUSED_HASH_MISMATCH\nREFUSALS\n1 s X"
