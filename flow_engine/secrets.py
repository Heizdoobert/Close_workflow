"""Secret shapes shared by the redaction of stored text and the secrets gate (stdlib only, no imports from the engine)."""

from __future__ import annotations

import fnmatch
import itertools
import os
import re
from collections.abc import Mapping
from typing import Any

# likely secrets; masked before anything is written to state, reports or recipes (the goal in plan.json is user input, left as is)
SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN[ \t]?[A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END[ \t]?[A-Z ]*PRIVATE KEY-----|\Z)"), "[REDACTED]"),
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
SPLIT_ONE = re.compile(r"[\t\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
SPLIT = SPLIT_ONE
# where a secret starts: a split run in front of one of these becomes a word boundary in the drop view
PREFIX_START = re.compile(r"sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-|eyJ|(?i:bearer)")
# one name per SECRET_PATTERNS entry, shown in gate findings
RULE_NAMES = ["private-key", "sk-key", "aws-key", "github-token", "bearer-token", "assigned-secret", "slack-token", "jwt"]
SHAPE_RULES = {"private-key", "sk-key", "aws-key", "github-token", "slack-token", "jwt"}
# file names that look like secrets; .env.example and friends are templates, not secrets
SECRET_FILE_GLOBS = [".env", ".env.*", "*.pem", "*.key", "id_rsa", "id_ed25519", "credentials.json"]
SECRET_FILE_SAFE = [".env.example", ".env.sample", ".env.template"]
SECRET_ENV = re.compile(r"(?i)^(?!GIT_CONFIG_KEY_\d+$).*(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH)")  # GIT_CONFIG_KEY_n is a config name: dropping it leaves GIT_CONFIG_COUNT pointing at nothing and every git call fails
KEEP_AUTH = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN')


SPLIT_RUN = re.compile("(?:" + SPLIT_ONE.pattern + ")+")


def _drop_view(text: str, boundaries: bool) -> tuple[str, list[int]]:
    """text with every run of split bytes removed, and where each kept character sits in text. With boundaries, a run that comes
    before a secret prefix leaves one space instead, so the prefix keeps its word boundary (`x<TAB>sk-` reads `x sk-`). Linear, with
    the work done by string and regex operations."""
    n = len(text)
    runs = [(m.start(), m.end()) for m in SPLIT_RUN.finditer(text)]
    flat = SPLIT_RUN.sub("", text)
    mask = bytearray(b"\x01") * n
    for a, b in runs:
        mask[a:b] = bytes(b - a)
    where = list(itertools.compress(range(n), mask))
    marks: list[int] = []  # kept positions before which a space goes
    removed = 0
    for a, b in runs:
        k = a - removed  # the kept position of the first character after this run
        if boundaries and a > 0 and b < n and PREFIX_START.match(flat, k):
            marks.append(k)
        removed += b - a
    view: list[str] = []
    index: list[int] = []
    pos = 0
    for k in marks:
        view += [flat[pos:k], " "]
        index += where[pos:k] + [where[k]]
        pos = k
    view.append(flat[pos:])
    index += where[pos:]
    return "".join(view), index


def _loose(rx: re.Pattern[str]) -> re.Pattern[str]:
    """rx without its trailing \\b, for the split views only: `...ZZZZ<TAB>end` reads `...ZZZZend`, where the end boundary is lost. The
    raw pass keeps the full rule, and the leading \\b stays, so a prefix still needs a real boundary. Cost: a key-shaped run longer than
    the fixed length (AKIA + 16) that a split view reads as one token is masked from its start."""
    if rx.pattern.endswith(r"\b"):
        return re.compile(rx.pattern[:-2], rx.flags)
    return rx


def _views(text: str) -> list[tuple[str, list[int] | None]]:
    """Three copies a split secret can read as one token: the plain drop view (a token glued across its split bytes), the bounded drop view
    (the same, with a space before a prefix that follows a split, so the prefix keeps its boundary), and the spaced view (every split byte
    a space, so a key followed by a tab and a word keeps its end boundary). Each with the index of its characters in text (None when
    they are the same positions)."""
    plain, plain_at = _drop_view(text, boundaries=False)  # a token is matched whole, even one with a prefix inside it
    bounded, bounded_at = _drop_view(text, boundaries=True)  # a prefix after a split keeps its boundary
    return [(plain, plain_at), (bounded, bounded_at), (SPLIT_ONE.sub(" ", text), None)]


def _masked(text: str, rules: list[tuple[re.Pattern[str], str]]) -> str:
    """text with every match of rules masked. Text with no split byte: the rules in turn, as before. Text with one: the rules run on the
    text and on its drop view, each match maps back to its span in text, and overlapping spans merge (so a key the raw pass cut short is
    still masked to its end). Nothing is read from a masked copy, so no span is hidden by an earlier one."""
    if not SPLIT.search(text):
        for rx, repl in rules:
            text = rx.sub(repl, text)
        return text
    spans: list[tuple[int, int, str]] = []
    views = _views(text)
    for rx, repl in rules:
        for m in rx.finditer(text):
            spans.append((m.start(), m.end(), m.expand(repl)))
        for view, index in views:
            for m in _loose(rx).finditer(view):
                if m.end() > m.start():
                    a, b = (m.start(), m.end()) if index is None else (index[m.start()], index[m.end() - 1] + 1)
                    spans.append((a, b, m.expand(repl)))
    spans.sort(key=lambda t: (t[0], -t[1]))
    parts: list[str] = []
    pos = 0
    group: tuple[int, int, str] | None = None
    for a, b, rep in spans + [(len(text) + 1, len(text) + 1, "")]:
        if group is not None and a <= group[1]:
            group = (group[0], max(group[1], b), group[2])
            continue
        if group is not None:
            parts += [text[pos:group[0]], group[2]]
            pos = group[1]
        group = (a, b, rep)
    return "".join(parts) + text[pos:]


def redact(text: Any) -> str:
    """Mask likely secrets (keys, tokens, passwords, private key blocks) in text; the surrounding words stay. A secret split by a tab or an
    invisible byte is masked too."""
    out: str = "" if text is None else str(text)
    return _masked(out, SECRET_PATTERNS)


def redact_shapes(text: Any) -> str:
    """Mask only the secrets with a fixed shape (private key block, sk-, AKIA, gh tokens). For code a model must read: the assigned-secret rule would also rewrite `token = self.next_token()`."""
    out: str = "" if text is None else str(text)
    shapes = [(rx, repl) for (rx, repl), name in zip(SECRET_PATTERNS, RULE_NAMES) if name in SHAPE_RULES]
    return _masked(out, shapes)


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
        views += [view for view, _ in _views(line)]  # detect_secrets reads the loose rules on them below
    return [name for (rx, _), name in zip(SECRET_PATTERNS, RULE_NAMES)
            if rx.search(line) or any(_loose(rx).search(v) for v in views[1:])]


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
