"""Human-confirmation gate (flow-task refuses to act without the user's OK) and flexible model config.

The gate is the default: enqueue/approve/exec/submit are refused without --confirm or a typed yes; FLOW_ASK_USER is ignored.
The model defaults are env-overridable (FLOW_CODE_MODEL / FLOW_GENERAL_MODEL / FLOW_AGY_MODEL / FLOW_POLICY).
"""
import os
import subprocess
import sys

import pytest

from flow_engine import agents, cli, engine

posix = pytest.mark.skipif(sys.platform == "win32", reason="piped stdin simulation is POSIX")


def test_require_confirm_refuses_without_any_confirmation(monkeypatch):
    monkeypatch.delenv("FLOW_ASK_USER", raising=False)
    with pytest.raises(ValueError, match="not confirmed"):
        agents.require_confirm("enqueue", [])  # the CLI catches this and prints a clean error


def test_require_confirm_passes_with_flag(monkeypatch):
    monkeypatch.delenv("FLOW_ASK_USER", raising=False)
    agents.require_confirm("enqueue", ["do it", "--confirm"])  # must not raise


def test_require_confirm_automation_escape(monkeypatch):
    # FLOW_ASK_USER=0 is no longer an escape: human approval is not skipped
    test_ask_user_zero_does_not_skip_human_approval(monkeypatch)


def test_ask_user_zero_does_not_skip_human_approval(monkeypatch):
    monkeypatch.setenv("FLOW_ASK_USER", "0")
    with pytest.raises(ValueError, match="not confirmed"):
        agents.require_confirm("enqueue", [])


@pytest.mark.parametrize("value", ["off", "false"])
def test_ask_user_off_and_false_are_refused(monkeypatch, value):
    monkeypatch.setenv("FLOW_ASK_USER", value)
    with pytest.raises(ValueError, match="not confirmed"):
        agents.require_confirm("enqueue", [])


def test_cli_enqueue_refused_without_confirm(fake_redis, capsys, monkeypatch):
    monkeypatch.delenv("FLOW_EXEC", raising=False)
    monkeypatch.delenv("FLOW_ASK_USER", raising=False)
    assert cli.main(["enqueue", "later"]) == 1
    assert "not confirmed" in capsys.readouterr().err
    assert not list(engine.INCOMING.glob("*.txt"))  # nothing was queued
    assert cli.main(["enqueue", "later", "--confirm"]) == 0
    assert len(list(engine.INCOMING.glob("*.txt"))) == 1


@posix
def test_cli_enqueue_asks_and_honours_a_typed_answer(fake_redis, monkeypatch, capsys):
    monkeypatch.delenv("FLOW_EXEC", raising=False)
    monkeypatch.delenv("FLOW_ASK_USER", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class Tty:
        def __init__(self, answer):
            self._a = answer

        def isatty(self):
            return True

        def readline(self):
            return self._a

    monkeypatch.setattr(sys, "stdin", Tty("n\n"))
    assert cli.main(["enqueue", "later"]) == 1
    assert "cancelled" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", Tty("y\n"))
    assert cli.main(["enqueue", "later"]) == 0
    assert len(list(engine.INCOMING.glob("*.txt"))) == 1


def test_cli_approve_refused_without_confirm(monkeypatch, capsys):
    monkeypatch.delenv("FLOW_ASK_USER", raising=False)
    monkeypatch.setattr(cli.plan, "approve", lambda *a, **k: pytest.fail("must not run"))
    assert cli.main(["approve", "p1"]) == 1
    assert "not confirmed" in capsys.readouterr().err


def test_code_model_is_env_overridable(monkeypatch):
    assert agents.policy_chain("gemini-3.8-flash-high") == ["agy:gpt-oss-120b-medium!"]  # the default
    monkeypatch.setenv("FLOW_CODE_MODEL", "qwen3.8:27B-256K")
    assert agents.policy_chain("gemini-3.8-flash-high") == ["agy:qwen3.8:27B-256K!"]


def test_general_model_is_env_overridable(monkeypatch):
    assert agents.policy_chain("gemini-3.8-flash-high", "general") == ["agy:gemini-3.8-flash-high", "agy:gemini-3.8-flash-low"]
    monkeypatch.setenv("FLOW_GENERAL_MODEL", "qwen3.8:27B-256K")
    assert agents.policy_chain("gemini-3.8-flash-high", "general") == ["agy:gemini-3.8-flash-high", "agy:qwen3.8:27B-256K"]


def test_policy_off_never_rewrites_the_callers_model(monkeypatch):
    monkeypatch.setenv("FLOW_POLICY", "off")
    assert agents.policy_chain("gemini-3.8-flash-high") == []
    assert agents.policy_chain("GPT-OSS 120B (Medium)") == []  # even the pinned case is disabled
    assert agents.policy_chain(None) == []


def test_agy_default_model_is_env_overridable(monkeypatch):
    assert agents.agy_default_model() == "gpt-oss-120b-medium"
    monkeypatch.setenv("FLOW_AGY_MODEL", "qwen3.8:27B-256K")
    assert agents.agy_default_model() == "qwen3.8:27B-256K"
