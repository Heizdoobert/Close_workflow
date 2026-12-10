"""SRS v3.0 notifications: Telegram webhook + owner SMTP email, best-effort with log on failure."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from flow_engine import engine, notify

STATE = {"telegram_posts": [], "fail_telegram": False}


class _FakeTelegram(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        STATE["telegram_posts"].append(json.loads(self.rfile.read(n)))
        if STATE["fail_telegram"]:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"ok":false}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


@pytest.fixture
def fake_telegram(monkeypatch):
    STATE["telegram_posts"], STATE["fail_telegram"] = [], False
    srv = HTTPServer(("127.0.0.1", 0), _FakeTelegram)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("FLOW_TELEGRAM_TOKEN", "123:TEST")
    monkeypatch.setenv("FLOW_TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("FLOW_TELEGRAM_API", f"http://127.0.0.1:{srv.server_address[1]}")
    yield srv
    srv.shutdown()


def test_telegram_disabled_without_config(monkeypatch):
    monkeypatch.delenv("FLOW_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert not notify.telegram_enabled()
    ok, detail = notify.send_telegram("x")
    assert not ok and "not configured" in detail


def test_telegram_send_succeeds(fake_telegram, monkeypatch):
    # conftest's isolated_config_env strips every FLOW_* var per test: set them here
    monkeypatch.setenv("FLOW_TELEGRAM_TOKEN", "123:TEST")
    monkeypatch.setenv("FLOW_TELEGRAM_CHAT_ID", "42")
    ok, detail = notify.send_telegram("flow-task done: task 1")
    assert ok
    assert len(STATE["telegram_posts"]) == 1
    assert STATE["telegram_posts"][0]["text"] == "flow-task done: task 1"
    assert STATE["telegram_posts"][0]["chat_id"] == "42"


def test_telegram_failure_is_reported_not_raised(fake_telegram, monkeypatch):
    monkeypatch.setenv("FLOW_TELEGRAM_TOKEN", "123:TEST")
    monkeypatch.setenv("FLOW_TELEGRAM_CHAT_ID", "42")
    STATE["fail_telegram"] = True
    ok, detail = notify.send_telegram("x")
    assert not ok and detail


def test_notify_writes_the_log_line(fake_telegram, fake_redis, monkeypatch):
    monkeypatch.setenv("FLOW_TELEGRAM_TOKEN", "123:TEST")
    monkeypatch.setenv("FLOW_TELEGRAM_CHAT_ID", "42")
    outcomes = notify.notify("done", "77", detail="all good", cost_usd=0.25)
    assert outcomes.get("telegram", {}).get("ok") is True
    lines = engine.LOG.read_text(encoding="utf-8").splitlines() if engine.LOG.exists() else []
    recs = [json.loads(l) for l in lines if '"notify"' in l]
    assert recs and recs[-1]["task_id"] == "77" and recs[-1]["status"] == "done"


def test_notify_survives_a_dead_telegram(fake_telegram, fake_redis, monkeypatch):
    STATE["fail_telegram"] = True
    outcomes = notify.notify("failed", "78", detail="boom")
    assert outcomes.get("telegram", {}).get("ok") is False  # logged, never raised


def test_email_disabled_without_smtp_config(monkeypatch):
    for k in ("FLOW_SMTP_HOST", "FLOW_SMTP_USER"):
        monkeypatch.delenv(k, raising=False)
    assert not notify.smtp_enabled()
    ok, detail = notify.send_email("s", "b")
    assert not ok and "not configured" in detail


def test_email_send_uses_smtp(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["addr"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, user, password):
            sent["login"] = user

        def send_message(self, msg):
            sent["to"] = msg["To"]
            sent["subject"] = msg["Subject"]

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("FLOW_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FLOW_SMTP_PORT", "587")
    monkeypatch.setenv("FLOW_SMTP_USER", "owner@example")
    monkeypatch.setenv("FLOW_NOTIFY_EMAIL", "anhbop1403@gmail.com")
    ok, detail = notify.send_email("subj", "body")
    assert ok and sent["addr"] == ("smtp.example", 587) and sent["tls"] is True


def test_email_ssl_mode_uses_smtp_ssl(monkeypatch):
    """EVAL #5: FLOW_SMTP_SSL=1 must use implicit TLS (SMTP_SSL), not a plain SMTP+starttls."""
    used = {}

    class FakeSMTPSSL:
        def __init__(self, host, port, timeout=None):
            used["factory"] = "SMTP_SSL"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, password):
            used["login"] = user

        def send_message(self, msg):
            used["sent"] = True

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTPSSL)
    monkeypatch.setenv("FLOW_SMTP_SSL", "1")
    monkeypatch.setenv("FLOW_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("FLOW_SMTP_PORT", "465")
    monkeypatch.setenv("FLOW_SMTP_USER", "owner@example")
    ok, detail = notify.send_email("subj", "body")
    assert ok and used["factory"] == "SMTP_SSL" and used.get("sent")
