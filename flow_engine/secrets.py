"""Secret shapes shared by the redaction of stored text and the secrets gate (stdlib only, no imports from the engine)."""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping
from typing import Any

# likely secrets; masked before anything is written to state, reports or recipes (the goal in plan.json is user input, left as is)
SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"), "[REDACTED]"),
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{12,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED]"),
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/\-]{8,}=*"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?key|secret[_-]?key|token|secret|password|passwd)[\"']?\s*[:=]\s*[\"']?)(?!(?-i:\[REDACTED\])(?![^\s\"',;]))[^\s\"',;]{6,}"), r"\1[REDACTED]"),
    # keyword-free credential shapes: a value that is itself a known secret (no `key=` next to it). Both have a
    # distinctive fixed form, so they do not match a git SHA, UUID, file path or task id (see tests).
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b"), "[REDACTED]"),
]
# not text: C0 except \n and \t, DEL, C1, soft hyphen, zero-width and bidi format characters (claims removes these first)
INVIS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
# bytes that can split a secret without being text: a tab, or any invisible byte
SPLIT = re.compile("\t|" + INVIS.pattern)
# one name per SECRET_PATTERNS entry, shown in gate findings
RULE_NAMES = ["private-key", "sk-key", "aws-key", "github-token", "bearer-token", "assigned-secret", "slack-token", "jwt"]
SHAPE_RULES = {"private-key", "sk-key", "aws-key", "github-token", "slack-token", "jwt"}
# file names that look like secrets; .env.example and friends are templates, not secrets
SECRET_FILE_GLOBS = [".env", ".env.*", "*.pem", "*.key", "id_rsa", "id_ed25519", "credentials.json"]
SECRET_FILE_SAFE = [".env.example", ".env.sample", ".env.template"]
SECRET_ENV = re.compile(r"(?i)^(?!GIT_CONFIG_KEY_\d+$).*(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH)")  # GIT_CONFIG_KEY_n is a config name: dropping it leaves GIT_CONFIG_COUNT pointing at nothing and every git call fails
KEEP_AUTH = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN')


def _collapsed(text: str, tab: str | None) -> tuple[str, list[int]]:
    """text without invisible bytes, its tabs kept as tab or dropped (tab None), and where each kept character sits in text."""
    chars: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        if INVIS.fullmatch(ch):
            continue
        if ch == "\t":
            if tab is None:
                continue
            ch = tab
        chars.append(ch)
        index.append(i)
    return "".join(chars), index


def _unsplit(text: str, rules: list[tuple[re.Pattern[str], str]]) -> str:
    """Mask a secret that a tab or an invisible byte splits. The rules run on copies with those bytes dropped, and with tabs as spaces
    (so a PEM header `BEGIN<TAB>RSA` matches); each match maps back to its span in text. Text with no such byte is returned as is."""
    if not SPLIT.search(text):
        return text
    for tab in (None, " "):
        copy, index = _collapsed(text, tab)
        spans = sorted((index[m.start()], index[m.end() - 1] + 1, m.expand(repl))
                       for rx, repl in rules for m in rx.finditer(copy) if m.end() > m.start())
        parts: list[str] = []
        pos = 0
        for a, b, rep in spans:
            if a < pos:
                continue
            parts += [text[pos:a], rep]
            pos = b
        text = "".join(parts) + text[pos:]
    return text


def redact(text: Any) -> str:
    """Mask likely secrets (keys, tokens, passwords, private key blocks) in text; the surrounding words stay. A secret split by a tab or an
    invisible byte is masked too."""
    out: str = "" if text is None else str(text)
    for rx, repl in SECRET_PATTERNS:
        out = rx.sub(repl, out)
    return _unsplit(out, SECRET_PATTERNS)


def redact_shapes(text: Any) -> str:
    """Mask only the secrets with a fixed shape (private key block, sk-, AKIA, gh tokens). For code a model must read: the assigned-secret rule would also rewrite `token = self.next_token()`."""
    out: str = "" if text is None else str(text)
    shapes = [(rx, repl) for (rx, repl), name in zip(SECRET_PATTERNS, RULE_NAMES) if name in SHAPE_RULES]
    for rx, repl in shapes:
        out = rx.sub(repl, out)
    return _unsplit(out, shapes)


def redact_obj(o: Any) -> Any:
    """redact() applied to every string inside a JSON-able value. Never redact the serialised text instead: a mask that swallows a closing quote or brace leaves a file that no longer parses."""
    if isinstance(o, dict):
        return {redact_obj(k) if isinstance(k, str) else k: redact_obj(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [redact_obj(v) for v in o]
    return redact(o) if isinstance(o, str) else o


def redact_deep(o: Any) -> Any:
    """Recursive redaction of a JSON-able value: every string value AND every dict key goes through
    redact(); the shape is preserved (dict stays dict, list stays list, scalars pass through) and the
    input is never mutated. Same traversal as redact_obj, exposed as the documented deep-walk entry
    point for callers that must redact nested structures key-by-key."""
    return redact_obj(o)


def detect_secrets(text: Any) -> list[str]:
    """Rule names that match in a text (order of SECRET_PATTERNS). The single fail-closed primitive:
    `scan_line` is its one-line view, `has_secret` its boolean. A non-empty result means 'treat as a secret'."""
    line = "" if text is None else str(text)
    views = [line]
    if SPLIT.search(line):
        views += [_collapsed(line, None)[0], _collapsed(line, " ")[0]]
    return [name for (rx, _), name in zip(SECRET_PATTERNS, RULE_NAMES) if any(rx.search(v) for v in views)]


def scan_line(line: Any) -> list[str]:
    """Names of the secret rules that match one line of text. Never returns the matched text."""
    return detect_secrets(line)


def has_secret(text: Any) -> bool:
    """True when any secret shape is present in the text. Gate and writers use this to fail closed instead of guess."""
    return bool(detect_secrets(text))


def secret_file_name(path: str) -> bool:
    """True when the file name (not its content) looks like a secret file."""
    base = os.path.basename(path)
    if base in SECRET_FILE_SAFE:
        return False
    return any(fnmatch.fnmatchcase(base, g) for g in SECRET_FILE_GLOBS)


def agent_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for a sub-agent: no name that matches SECRET_ENV, except KEEP_AUTH and FLOW_AGENT_ENV_KEEP."""
    keep = set(KEEP_AUTH) | {n.strip() for n in os.environ.get('FLOW_AGENT_ENV_KEEP', '').split(',') if n.strip()}
    env = {k: v for k, v in os.environ.items() if k in keep or not SECRET_ENV.search(k)}
    if extra:
        env.update(extra)
    return env


def no_secret_env() -> dict[str, str]:
    """Environment for test code and acceptance commands: every name that matches SECRET_ENV is dropped, with no exception."""
    return {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}
