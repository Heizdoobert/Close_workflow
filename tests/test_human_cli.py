import pytest

from flow_engine import cli, engine, human


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("FLOW_ASK_USER", raising=False)
    monkeypatch.delenv("FLOW_EXEC", raising=False)


def _boom(*a, **k):
    pytest.fail("must not run")


@pytest.mark.no_human
def test_retry_without_confirm_is_refused(monkeypatch, capsys):
    monkeypatch.setattr(cli.plan, "retry", _boom)
    assert cli.main(["retry", "p1"]) == 1
    assert "not confirmed" in capsys.readouterr().err


@pytest.mark.no_human
def test_selftest_without_confirm_is_refused(monkeypatch):
    real_run = cli.selftest.run
    monkeypatch.setattr(cli.selftest, "run", _boom)
    assert cli.main(["selftest"]) == 1
    with pytest.raises(human.HumanRequired):
        real_run()


@pytest.mark.no_human
def test_retry_with_confirm_grants(monkeypatch):
    seen = []
    monkeypatch.setattr(cli.plan, "retry", lambda *a, **k: seen.append(human.granted()))
    assert cli.main(["retry", "p1", "--confirm"]) == 0
    assert seen == [True]


@pytest.mark.no_human
def test_enqueue_ask_user_zero_without_confirm_is_refused(monkeypatch, fake_redis):
    monkeypatch.setenv("FLOW_ASK_USER", "0")
    assert cli.main(["enqueue", "later"]) == 1
    assert not list(engine.INCOMING.glob("*.txt"))


@pytest.mark.no_human
def test_enqueue_with_confirm_queues(monkeypatch, fake_redis):
    assert cli.main(["enqueue", "later", "--confirm"]) == 0
    assert len(list(engine.INCOMING.glob("*.txt"))) == 1


@pytest.mark.no_human
def test_approve_ask_user_zero_is_refused(monkeypatch):
    monkeypatch.setenv("FLOW_ASK_USER", "0")
    monkeypatch.setattr(cli.plan, "approve", _boom)
    assert cli.main(["approve", "p1"]) == 1
