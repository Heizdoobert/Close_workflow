"""SRS v3.0 notifications: Telegram webhook + owner SMTP email.

Both channels are best-effort: a notification failure is logged (one JSON line in
logs/flow_engine.log) and never breaks the task. Config comes from env only —
no secret is ever written to disk by this module.
"""

from __future__ import annotations

import datetime
import json
import os
import smtplib
import urllib.error
import urllib.request
from email.message import EmailMessage
from typing import Any

from flow_engine.secrets import redact

# Audit C3: notify must not import engine (that edge closed the engine/notify/backup cycle).
# The engine installs its JSON-line writer here; without it the outcome log line is skipped
# (notifications and their results are unchanged — the line was always best-effort).
_log_sink: Any = None


def set_log_sink(fn: Any) -> None:
    """Install the log-line writer (engine does this at import time; tests may point it elsewhere)."""
    global _log_sink
    _log_sink = fn


def _telegram_token() -> str:
    return os.environ.get("FLOW_TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or ""


def _telegram_chat() -> str:
    return os.environ.get("FLOW_TELEGRAM_CHAT_ID") or os.environ.get("TELEGRAM_HOME_CHANNEL_THREAD_ID") or ""


def telegram_enabled() -> bool:
    return bool(_telegram_token() and _telegram_chat())


def _telegram_api() -> str:
    return os.environ.get("FLOW_TELEGRAM_API") or "https://api.telegram.org"


def send_telegram(text: str, timeout: float = 10) -> tuple[bool, str]:
    """One bot API message. Returns (ok, detail). Never raises."""
    if not telegram_enabled():
        return False, "telegram not configured (FLOW_TELEGRAM_TOKEN + FLOW_TELEGRAM_CHAT_ID)"
    body = json.dumps({"chat_id": _telegram_chat(), "text": text[:4000],
                       "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"{_telegram_api()}/bot{_telegram_token()}/sendMessage",
                                 data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            json.loads(r.read().decode("utf-8", "replace"))
        return True, "sent"
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as e:
        return False, redact(f"{type(e).__name__}: {e}")[:200]


def smtp_enabled() -> bool:
    return bool(os.environ.get("FLOW_SMTP_HOST") and os.environ.get("FLOW_SMTP_USER"))


def send_email(subject: str, body: str, to: str | None = None, timeout: float = 15) -> tuple[bool, str]:
    """Owner SMTP relay (STARTTLS or SSL). Returns (ok, detail). Never raises; failures are logged."""
    to = to or os.environ.get("FLOW_NOTIFY_EMAIL") or ""  # F12: no hardcoded personal fallback — unconfigured installs get a clear "not configured" instead of emailing a real person
    host = os.environ.get("FLOW_SMTP_HOST") or ""
    port = int(os.environ.get("FLOW_SMTP_PORT") or 587)
    user = os.environ.get("FLOW_SMTP_USER") or ""
    password = os.environ.get("FLOW_SMTP_PASSWORD") or ""
    if not host or not user:
        return False, "smtp not configured (FLOW_SMTP_HOST + FLOW_SMTP_USER)"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, to, subject
    msg.set_content(body)
    ssl_mode = os.environ.get("FLOW_SMTP_SSL") == "1"
    try:
        # FLOW_SMTP_SSL=1 -> implicit TLS (SMTP_SSL, port 465); otherwise STARTTLS upgrade (port 587).
        # (EVAL #5: the knob was inverted — SSL=1 skipped starttls but still used a plain connection.)
        factory = smtplib.SMTP_SSL if ssl_mode else smtplib.SMTP
        with factory(host, port, timeout=timeout) as s:
            if not ssl_mode:
                s.starttls()
            if password:
                s.login(user, password)
            s.send_message(msg)
        return True, "sent"
    except (smtplib.SMTPException, OSError, ValueError) as e:
        return False, redact(f"{type(e).__name__}: {e}")[:200]


def notify(status: Any, task_id: Any, detail: Any = "", cost_usd: float | None = None, sha_pr: str = "") -> dict[str, Any]:
    """Fire every configured channel for one task event. Never raises: a broken notifier
    must not take the task down with it. Each outcome lands in the engine JSON log."""
    text = f"flow-task {status}: task {task_id}"
    if detail:
        text += f"\n{redact(str(detail))[:500]}"
    if cost_usd is not None:
        text += f"\ncost: ${cost_usd}"
    if sha_pr:
        text += f"\n{sha_pr}"
    outcomes: dict[str, Any] = {}
    if telegram_enabled():
        ok, why = send_telegram(text)
        outcomes["telegram"] = {"ok": ok, "detail": why}
    if smtp_enabled():
        ok, why = send_email(f"flow-task {status}: task {task_id}", text)
        outcomes["email"] = {"ok": ok, "detail": why}
    if outcomes and _log_sink is not None:
        # same timestamp format as engine.now(); the seam keeps notify engine-free (audit C3)
        _log_sink(json.dumps({"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                              "event": "notify", "task_id": str(task_id), "status": status, **outcomes}, ensure_ascii=False))
    return outcomes