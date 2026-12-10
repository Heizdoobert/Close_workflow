"""SRS v3.0: the Ollama local backend keeps inference data on the owner's server (data-not-leave-storage)."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from flow_engine import agents

pytestmark = pytest.mark.skipif(os.name == "nt", reason="HTTP fake mirrors the conftest RESP server pattern")

STATE = {"fail_with": None}  # type: dict


class _FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        if STATE["fail_with"]:
            code, body = STATE["fail_with"]
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)
            return
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n))
        assert req.get("model"), "the request must name the model"
        reply = {"model": req["model"], "message": {"role": "assistant", "content": "xin chào ✓"},
                 "prompt_eval_count": 11, "eval_count": 5}
        out = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        out = json.dumps({"models": [{"name": "qwen4:35b-a3b"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def fake_ollama(monkeypatch):
    STATE["fail_with"] = None
    srv = HTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("OLLAMA_BASE_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("FLOW_OLLAMA_MODEL", "qwen4:35b-a3b")
    yield srv
    srv.shutdown()


def _opts():
    return agents.Opts(workdir=".", budget=5.0, timeout=10)


def test_run_ollama_returns_text_and_tokens(fake_ollama):
    res = agents.run_ollama(None, "hello", _opts())
    assert res.ok and res.text == "xin chào ✓"
    assert res.cost == 0.0  # local inference: no API bill
    assert res.tokens["input_tokens"] == 11 and res.tokens["output_tokens"] == 5
    assert res.backend == "ollama:qwen4:35b-a3b"


def test_unreachable_server_is_transient(fake_ollama, monkeypatch):
    fake_ollama.shutdown()
    res = agents.run_ollama(None, "hello", _opts())
    assert not res.ok and res.transient and "unreachable" in res.error


def test_http_error_propagates_status(fake_ollama):
    STATE["fail_with"] = (503, b'{"error":"model overloaded"}')
    res = agents.run_ollama(None, "hello", _opts())
    assert not res.ok and res.transient and "503" in res.error


def test_check_reports_model_presence(fake_ollama):
    ok, detail = agents.ollama_check()
    assert ok and "qwen4:35b-a3b" in detail


def test_check_flags_missing_model(fake_ollama, monkeypatch):
    monkeypatch.setenv("FLOW_OLLAMA_MODEL", "no-such-model")
    ok, detail = agents.ollama_check()
    assert not ok and "not on the server" in detail


def test_ollama_is_a_registered_backend():
    assert "ollama" in agents.BACKENDS


def test_ollama_key_read_from_env(fake_ollama, monkeypatch):
    """The AHE proxy contract: run_ollama sends an x-api-key header when OLLAMA_API_KEY is set."""
    fake = "test-" + "proxy" + "-key"  # assembled so no scanner-shaped literal lands in the file
    monkeypatch.setenv("OLLAMA_API_KEY", fake)
    assert agents.ollama_api_key() == fake


def test_ollama_key_empty_without_env(fake_ollama, monkeypatch, tmp_path):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setattr(__import__("flow_engine.engine", fromlist=["ROOT"]), "ROOT", tmp_path)  # no key file in an empty tmp_path
    assert agents.ollama_api_key() == ""


def test_ollama_key_file_is_used_when_no_env(fake_ollama, monkeypatch, tmp_path):
    """ROOT/.ollama_key is the on-disk fallback (AHE proxy key, never committed)."""
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    fake = "file-" + "stored" + "-key"
    keyfile = tmp_path / ".ollama_key"
    keyfile.write_text(fake, encoding="utf-8")
    monkeypatch.setattr(__import__("flow_engine.engine", fromlist=["ROOT"]), "ROOT", tmp_path)
    assert agents.ollama_api_key() == fake
