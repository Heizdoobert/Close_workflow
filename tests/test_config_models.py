"""config.toml exposes the flexible model settings (code_model/general_model/agy_model/policy/ask_user) and the sandbox backend (sandbox/kiri_image)."""
import os
import textwrap

import pytest

from flow_engine import agents, engine

FLEX_KEYS = ("FLOW_CODE_MODEL", "FLOW_GENERAL_MODEL", "FLOW_AGY_MODEL", "FLOW_POLICY", "FLOW_ASK_USER",
             "FLOW_SANDBOX", "FLOW_KIRI_IMAGE")


@pytest.fixture
def config_root(monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "ROOT", tmp_path)
    (tmp_path / "config.toml").write_text(textwrap.dedent("""
        [models]
        code_model = "qwen3.8:27B-256K"
        general_model = "qwen3.8:27B-256K"
        agy_model = "qwen3.8:27B-256K"
        policy = "off"
        ask_user = "0"
        sandbox = "kiri"
        kiri_image = "local/toolchain:test"
    """), encoding="utf-8")
    for k in FLEX_KEYS:
        monkeypatch.delenv(k, raising=False)  # guarantee they start absent
    yield tmp_path
    for k in FLEX_KEYS:
        os.environ.pop(k, None)  # engine.load_config() does os.environ.setdefault: remove what the test created


def test_config_toml_feeds_the_flexible_model_settings(config_root, monkeypatch):
    engine.load_config()
    assert agents.code_model() == "qwen3.8:27B-256K"
    assert agents.general_model() == "qwen3.8:27B-256K"
    assert agents.agy_default_model() == "qwen3.8:27B-256K"
    assert agents.policy_chain("gemini-3.8-flash-high") == []  # policy off from config
    assert agents.policy_chain("gemini-3.8-flash-high", "general") == []


def test_a_real_env_var_wins_over_config_toml(config_root, monkeypatch):
    monkeypatch.setenv("FLOW_CODE_MODEL", "from-env")
    engine.load_config()
    assert agents.code_model() == "from-env"


def test_config_toml_feeds_the_sandbox_backend(config_root, monkeypatch):
    engine.load_config()
    assert os.environ["FLOW_SANDBOX"] == "kiri"
    assert os.environ["FLOW_KIRI_IMAGE"] == "local/toolchain:test"
    from flow_engine import sandbox
    assert sandbox._BACKENDS["kiri"] is not None  # the config key names a real backend


def test_unknown_models_key_is_rejected(config_root, monkeypatch):
    (config_root / "config.toml").write_text('[models]\nmystery = "x"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="mystery"):
        engine.load_config()
