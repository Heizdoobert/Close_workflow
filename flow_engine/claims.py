"""Checks on what the planner and the agents claim (stdlib only).

write_analysis saves the planner's analysis as analysis.md before any step runs; check_research flags research files that
are not real files in the worktree; machine_check reruns each finished step's acceptance command and compares the result
with the PASS/FAIL the agent claimed. The harness cannot verify that a root cause or spec is true, only these facts.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import re
import tempfile
from collections.abc import Callable, Mapping
from typing import Any, TypedDict

from flow_engine.secrets import INVIS, redact


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def _analysis_lines(analysis: Mapping[str, Any]) -> list[str]:
    lines = ["# Phân tích (analysis)", "", "## Research"]
    for item in analysis.get("research") or []:
        if isinstance(item, dict):
            lines.append(f"- `{_s(item.get('file'))}`: {_s(item.get('finding'))}")
    lines += ["", "## Root cause", _s(analysis.get("root_cause")), "", "## Approach", _s(analysis.get("approach")), "", "## Alternatives"]
    for item in analysis.get("alternatives") or []:
        if isinstance(item, dict):
            lines.append(f"- {_s(item.get('option'))}: {_s(item.get('rejected_because'))}")
    blast_raw = analysis.get("blast_radius")
    blast: dict[str, Any] = blast_raw if isinstance(blast_raw, dict) else {}
    lines += ["", "## Fix", _s(analysis.get("fix")), "", "## Blast radius"]
    for path in blast.get("affected") or []:
        lines.append(f"- affected: {_s(path)}")
    lines += [f"Risks: {_s(blast.get('risks'))}", "", "## Spec", _s(analysis.get("spec")), ""]
    return lines


def analysis_text(analysis: Mapping[str, Any]) -> str:
    """The exact text write_analysis stores: the analysis block as Markdown, redacted."""
    return redact("\n".join(_analysis_lines(analysis)))


def write_analysis(d: str | pathlib.Path, analysis: Any) -> pathlib.Path | None:
    """Write d/analysis.md (atomically, redacted) from the plan's analysis block. Returns the path, or None when there is no analysis."""
    if not analysis or not isinstance(analysis, dict):
        return None
    d = pathlib.Path(d)
    target = d / "analysis.md"
    text = analysis_text(analysis)
    fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".analysis-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target


def file_sha(path: str | pathlib.Path) -> str | None:
    """SHA-256 of the file's text (utf-8), or None when the file does not exist."""
    if not os.path.exists(path):
        return None
    text = pathlib.Path(path).read_text(encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def expected_sha(analysis: Any) -> str | None:
    """SHA-256 of analysis_text(analysis), or None when there is no analysis."""
    if not analysis or not isinstance(analysis, dict):
        return None
    return hashlib.sha256(analysis_text(analysis).encode("utf-8")).hexdigest()


def check_analysis(d: str | pathlib.Path, state: Mapping[str, Any] | None, analysis: Any) -> list[str]:
    """Blocker when d/analysis.md no longer matches the hash taken when the plan was made (state's analysis_sha first)."""
    expected = (state or {}).get("analysis_sha") or expected_sha(analysis)
    if not expected:
        return []
    actual = file_sha(pathlib.Path(d) / "analysis.md")
    if actual != expected:
        return ["claims: analysis.md không khớp hash lúc lập plan (có thể đã bị sửa)"]
    return []


def inside_root(root: str | pathlib.Path, rel: Any) -> pathlib.Path | None:
    """The real file at rel under root, or None when rel is not a relative path to a file that stays inside root (symlinks resolved)."""
    rel = "" if rel is None else str(rel)
    if not rel or "\\" in rel or "\x00" in rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    if ".." in pathlib.PurePosixPath(rel).parts:
        return None
    try:  # a name the OS refuses (too long, a NUL byte) is not a file inside root
        candidate = pathlib.Path(root) / rel
        if not candidate.is_file():
            return None
        real = os.path.realpath(candidate)
        base = os.path.realpath(root)
        if os.path.commonpath([real, base]) != base:
            return None
    except (OSError, ValueError):
        return None
    return pathlib.Path(real)


CITE = re.compile(r"(?<![\w/.:-])((?:[\w.-]+/)*[\w.-]+\.(?:py|sh|js|ts|tsx|json|toml|ya?ml|md|txt|cfg|ini|html|css|go|rs|java|rb|php)):(\d+)\b")
# a citation as agents write it: file:line "verbatim quote". The quote is optional; a citation without one is never verified.
# The path may be absolute and may hold backslashes or ".." so a citation the harness cannot attribute exactly is still matched
# (and then tagged), never read as a bare name. The closing quote must end the citation: `"x = "1""` is not the quote `x = `.
CITE_EXT = r"py|sh|bash|zsh|ps1|js|mjs|cjs|ts|tsx|jsx|vue|svelte|json|toml|ya?ml|md|rst|txt|csv|tsv|xml|proto|cfg|ini|gradle|tf|html|css|scss|less|sql|go|rs|java|kt|kts|scala|swift|dart|rb|php|cs|cpp|cc|c|h|hpp|lua|pl|ex|exs|zig|sol"
# a drive letter (C:\x, C:/x) and an absolute path are matched too; inside_root then decides, so an absolute Windows path is unverified
# A NUL byte is part of the path class, so `a\x00.py:1` is one citation (inside_root rejects it, so it is unverified and tagged), and a NUL
# after the extension (`a.py\x00:1`) is taken too. A NUL inside the quote makes verified_line return None. Nothing strips NUL before the scan.
CITE_REF = re.compile(r"(?<![\w/.:\\-])((?:[A-Za-z]:)?/?(?:[\w.\\\x00-]+[/\\])*(?:[\w.\\\x00-]+\.(?i:" + CITE_EXT + r")|(?i:Dockerfile|Makefile))\x00?):(\d+)\b"
                      r"""(?:\s+["“`]([^"”`\n]{3,200})["”`](?=[\s.,;:)\]]|$))?""")


def _relative(root: str | pathlib.Path, file: str) -> str:
    """An absolute path under root (POSIX, or a Windows drive path) as a forward-slash path relative to root (lexically); anything else
    unchanged, so inside_root decides it. On Windows relpath raises for another drive: that path is simply not under root."""
    if not os.path.isabs(file):
        return file
    for base in {os.path.abspath(root), os.path.realpath(root)}:
        try:
            rel = os.path.relpath(file, base)
        except ValueError:  # Windows: another drive, or a NUL byte
            continue
        if not os.path.isabs(rel) and rel != ".." and not rel.startswith(".." + os.sep):
            return rel.replace(os.sep, "/")
    return file


def verified_line(root: str | pathlib.Path, file: Any, quote: Any, want: int = 0, cache: dict[str, list[str]] | None = None) -> int | None:
    """The line of file (under root) where quote appears verbatim, the hit nearest to want; None when the file is not a real file inside root,
    cannot be read, or the quote is not in it. cache maps a real path to its lines, so one file is read once per caller."""
    quote = _s(quote)
    if len(quote) < 3 or "\x00" in quote:
        return None
    path = inside_root(root, _relative(root, _s(file)))
    if path is None:
        return None
    key = str(path)
    if cache is not None and key in cache:
        lines = cache[key]
    else:
        try:
            lines = path.read_text(errors="ignore").splitlines()
        except OSError:
            return None
        if cache is not None:
            cache[key] = lines
    hits = [n for n, line in enumerate(lines, 1) if quote in line]
    return min(hits, key=lambda n: abs(n - want)) if hits else None


class Citation(TypedDict):
    file: str
    line: int  # the line where the quote was found, or the line the agent wrote when it is not verified
    quote: str  # "" when the agent wrote no quote
    verified: bool


class Handoff(TypedDict):
    step: str
    summary: str  # redacted, citations tagged in place, at most HANDOFF_SUMMARY characters
    citations: list[Citation]  # the inline ones and at most HANDOFF_LISTED more; the rest is counted in more
    shown: int  # how many citations (in order) fit inside the summary; the rest are listed after it
    more: int  # citations past the stored list
    more_unverified: int  # how many of those are unverified


HANDOFF_SUMMARY = 500


def _scan(text: str, wt: str | pathlib.Path, poisoned: bool = False) -> list[tuple[re.Match[str], bool, int, str]]:
    """Each citation in text with its verdict, in order: (match, verified, line, quote). poisoned (the text held invisible bytes, see
    _normalize) makes every citation unverified: a removed byte may have split a citation the agent did not write literally."""
    cache: dict[str, list[str]] = {}
    out = []
    for m in CITE_REF.finditer(text):
        want = _line_no(m.group(2)) or 0
        quote = m.group(3) or ""
        n = verified_line(wt, m.group(1), quote, want, cache) if quote and not poisoned else None
        out.append((m, n is not None, n if n is not None else want, quote))
    return out


SENTINEL = "\x01"
SENTINEL_RE = re.compile(SENTINEL + r"(\d+)" + SENTINEL)


def _inline(raw: str, verdict: Callable[[int], bool], cut: int | None) -> tuple[str, list[int]]:
    """The text with citations inline, from the RAW text. Every citation is first replaced by a sentinel and the whole text is redacted,
    so a secret is masked as one region even when a citation splits it (a PEM body, say). A citation whose sentinel survives is shown
    (its own parts redacted, then tagged ` [UNVERIFIED]` when verdict(i) is false); one whose sentinel the redaction removed lies in a
    redacted region and is not shown. Shown citations are a prefix in order: once one is not shown, later ones are not either.
    cut (characters) is never inside a citation or its tag. Returns (text, indexes shown), with the whole output redacted once more."""
    matches = list(CITE_REF.finditer(raw))
    parts, last = [], 0
    for i, m in enumerate(matches):
        parts += [raw[last:m.start()], f"{SENTINEL}{i}{SENTINEL}"]
        last = m.end()
    parts.append(raw[last:])
    masked = redact("".join(parts))
    out: list[str] = []
    shown: list[int] = []
    size, stop = 0, False
    for j, tok in enumerate(SENTINEL_RE.split(masked)):
        if j % 2 == 0:  # text between citations: already redacted as a whole
            room = len(tok) if cut is None else max(0, cut - size)
            out.append(tok[:room])
            size += min(len(tok), room)
            continue
        idx = _line_no(tok)
        if stop or idx is None or idx != len(shown) or idx >= len(matches):
            stop = True
            continue
        piece = redact(matches[idx].group(0)) + ("" if verdict(idx) else " [UNVERIFIED]")
        if cut is not None and size + len(piece) > cut:
            stop = True
            continue
        out.append(piece)
        size += len(piece)
        shown.append(idx)
    return redact("".join(out)), shown


HANDOFF_LISTED = 10  # citations listed after the summary, and stored beyond the inline ones
HANDOFF_LINE = 240  # characters of one listed citation (its tag is never cut)
HANDOFF_TOTAL = 1500  # characters of a whole rendered handoff: the hard cap for what goes into a dependent prompt
COUNT_LINE_RESERVE = 90  # room kept for the "... and K more" line


def _line_no(value: Any) -> int | None:
    """A line number or index from text as an int, or None. A digit run longer than 9 is not one (int() of a huge run can raise)."""
    s = str(value)
    return int(s) if s.isascii() and s.isdigit() and len(s) <= 9 else None


def _cite_line(c: Citation) -> str:
    """One citation as a line, for the list of citations that are not inline. File and quote are redacted; the tag is kept whole."""
    quote = f' "{_show(c["quote"])}"' if c["quote"] else ""
    tag = "" if c["verified"] else " [UNVERIFIED]"
    body = f"- {_show(c['file'])}:{c['line']}{quote}"
    return body[: HANDOFF_LINE - len(tag)] + tag if len(body) + len(tag) > HANDOFF_LINE else body + tag


_ATOMS = (CITE_REF, re.compile(r"\[REDACTED\][\w./\\-]*:\d+(?: \"[^\"\n]*\")?(?: \[UNVERIFIED\])?"))


def _atoms(text: str) -> list[tuple[int, int]]:
    """Spans of the citations in text (a raw citation with its tag, or a redacted one), so a cut never splits one."""
    spans = []
    for m in CITE_REF.finditer(text):
        end = m.end() + (len(" [UNVERIFIED]") if text.startswith(" [UNVERIFIED]", m.end()) else 0)
        spans.append((m.start(), end))
    spans += [m.span() for m in _ATOMS[1].finditer(text)]
    return spans


def _cut_summary(text: str, limit: int) -> str:
    """text cut to at most limit characters, backed off out of any citation it would split."""
    if len(text) <= limit:
        return text
    cut = limit
    for start, end in _atoms(text):
        if start < cut < end:
            cut = start
    return text[:cut]


def _tail(cites: list[Citation], more: int, more_unverified: int, room: int) -> list[str]:
    """The citations that are not inline, as lines, within room characters; the rest are counted in one line.
    room is at least COUNT_LINE_RESERVE (render makes sure), so the count line always fits."""
    n = min(len(cites), HANDOFF_LISTED)
    while True:
        left = cites[n:]
        rest = len(left) + more
        unverified = sum(1 for c in left if not c["verified"]) + more_unverified
        count = f"... and {rest} more citations not listed ({unverified} unverified)" if rest else ""
        listed = [_cite_line(c) for c in cites[:n]]
        if sum(len(x) + 1 for x in listed) + (len(count) + 1 if count else 0) <= room or n == 0:
            return listed + ([count] if count else [])
        n -= 1


# the invisible bytes (INVIS, from secrets) are removed first, so nothing downstream (scan, redaction, sentinels) sees them
NOTE_RE = re.compile(r" \[(\d+) control chars removed \u2400\]$")
TAG_RE = re.compile(r" \[UNVERIFIED\]")


def _normalize(value: Any) -> tuple[str, int]:
    """The text without invisible bytes, and how many were removed. Every removal is noted in the text, and the citations in such a text
    are unverified: a removed byte may have split a citation the agent did not write literally."""
    clean, n = INVIS.subn("", _s(value))
    return clean, n


def _note(n: int) -> str:
    return f" [{n} control chars removed \u2400]" if n else ""


def _show(value: Any) -> str:
    """Display text for a stored value: invisible bytes removed, then redacted (so a secret split by one is still redacted)."""
    return redact(_normalize(value)[0])


def _build(step: str, text: str, wt: str | pathlib.Path, cut: int | None) -> Handoff:
    clean, n = _normalize(text)
    raw = clean.strip()  # a sentinel byte in agent text is removed by _normalize, so it can never read as a citation marker
    note = _note(n)  # counts toward the cut and is never cut
    scan = _scan(raw, wt, poisoned=n > 0)
    summary, shown = _inline(raw, lambda i: scan[i][1], None if cut is None else cut - len(note))
    summary += note
    keep = len(shown) + HANDOFF_LISTED
    cites: list[Citation] = [{"file": redact(m.group(1)), "line": line, "quote": redact(quote), "verified": ok} for m, ok, line, quote in scan[:keep]]
    rest = scan[keep:]
    return {"step": _s(step), "summary": summary, "citations": cites, "shown": len(shown),
            "more": len(rest), "more_unverified": sum(1 for x in rest if not x[1])}


def build_handoff(step: str, text: str, wt: str | pathlib.Path) -> Handoff:
    """What a finished step hands to the steps that depend on it: the redacted summary with each unverified citation tagged in place,
    cut at HANDOFF_SUMMARY characters on a citation boundary, and the citations that are not inline (at most HANDOFF_LISTED are stored)."""
    return _build(step, text, wt, HANDOFF_SUMMARY)


MAX_COUNT = 1_000_000  # a bound for the counts a stored record carries


def _count(value: Any, hi: int) -> int | None:
    """value when it is an int (not a bool) from 0 to hi, else None."""
    return value if type(value) is int and 0 <= value <= hi else None


def _coerce(c: Mapping[str, Any], poisoned: bool) -> Citation:
    """A stored citation with every field present and of its type. verified is true only when nothing about the record is tampered."""
    return {"file": _s(c.get("file")), "line": _line_no(c.get("line")) or 0, "quote": _s(c.get("quote")),
            "verified": c.get("verified") is True and not poisoned}


TRUST_NOTE = " [record not trusted \u2400]"  # a stored record with a field of the wrong type or a count out of range (no control byte)


def _sound(c: Mapping[str, Any]) -> bool:
    """A stored citation with exactly its four fields, each of its type."""
    return (set(c) <= {"file", "line", "quote", "verified"} and isinstance(c.get("file"), str)
            and isinstance(c.get("quote", ""), str) and _line_no(c.get("line")) is not None)


def render_handoff(h: Handoff) -> str:
    """The summary as stored, then the citations that are not inline, capped at HANDOFF_TOTAL characters in all. Nothing is dropped silently:
    the rest are counted, with how many are unverified. The note at the end of a summary is never cut.
    A stored record is not trusted. Invisible bytes in its summary or citation fields, a summary or citation field of the wrong type, or a
    count out of range make every citation in it unverified (inline and listed); the note then counts the invisible bytes, or says the
    record is not trusted. A record written before `shown` existed has a raw summary: there the citations are matched exactly (file,
    line, quote) against the stored verified ones, never by order."""
    raw_cites = [c for c in (h.get("citations") or []) if isinstance(c, dict)]
    current = "shown" in h
    summary_ok = isinstance(h.get("summary"), str)
    clean, n = _normalize(h.get("summary")) if summary_ok else ("", 0)
    note = NOTE_RE.search(clean)
    stored = int(note.group(1)) if note else 0  # a count is digits; the note is the last thing in a summary
    body = clean[: note.start()] if note else clean
    tampered = n + sum(_normalize(c.get(f))[1] for c in raw_cites for f in ("file", "quote"))
    shown = _count(h.get("shown", 0), len(raw_cites)) if current else 0
    more = _count(h.get("more", 0), MAX_COUNT)
    unverified_more = _count(h.get("more_unverified", 0), MAX_COUNT)
    untrusted = (not summary_ok or shown is None or more is None or unverified_more is None
                 or (more is not None and unverified_more is not None and unverified_more > more)
                 or not all(_sound(c) for c in raw_cites))
    poisoned = tampered > 0 or untrusted
    cites = [_coerce(c, poisoned) for c in raw_cites]
    count = stored + tampered
    note_text = _note(count) or (TRUST_NOTE if untrusted else "")
    limit = HANDOFF_TOTAL - COUNT_LINE_RESERVE - len(note_text)  # the count line always fits after the summary
    more_n = more or 0
    if current and not poisoned:  # a current record: the summary already carries its tags and redaction
        text = redact(body)
        shown_n = shown or 0
        if len(text) > limit:  # cut on a citation boundary; a citation cut off is listed, not inline
            text = _cut_summary(text, limit)
            shown_n = min(shown_n, len([1 for _ in _atoms(text)]))
        not_inline = cites[shown_n:]
        unverified_n = unverified_more or 0
    else:  # tampered, or a legacy record: the verdicts are made again here
        if current:
            text, verdict = TAG_RE.sub("", body), (lambda i: False)
        else:
            verified = {(c["file"], c["line"], c["quote"]) for c in cites if c["verified"]}
            text, verdict = body, (lambda i: False) if poisoned else (lambda i: _legacy_key(body, i) in verified)
        text, shown_idx = _inline(text, verdict, limit)
        if current:
            not_inline = cites[len(shown_idx):]
        else:
            done = {_legacy_key(body, i) for i in shown_idx}
            not_inline = [c for c in cites if (c["file"], c["line"], c["quote"]) not in done]
        unverified_n = more_n if poisoned else (unverified_more or 0)
    summary = text + note_text
    tail = _tail(not_inline, more_n, unverified_n, HANDOFF_TOTAL - len(summary))
    return summary + ("\n" + "\n".join(tail) if tail else "")


def _legacy_key(raw: str, i: int) -> tuple[str, int | None, str]:
    m = list(CITE_REF.finditer(raw))[i]
    return (redact(m.group(1)), _line_no(m.group(2)), redact(m.group(3) or ""))


def tag_citations(text: str, wt: str | pathlib.Path) -> str:
    """Free text (a reflection), redacted, with ` [UNVERIFIED]` after each citation that is not a verbatim line of the file in wt.
    A citation that is not inline is listed after the text (capped), so none is dropped silently."""
    return render_handoff(_build("", text, wt, None))


def check_research(analysis: Any, wt: str | pathlib.Path) -> list[str]:
    """Problems with the research files: each must be a relative path to an existing file inside the worktree."""
    problems = []
    for item in (analysis or {}).get("research") or []:
        file = _s(item.get("file", "")) if isinstance(item, dict) else ""
        if inside_root(wt, file) is None:
            problems.append(f"research không căn cứ: {file}")
    return problems


def machine_check(plan: Mapping[str, Any], state: Mapping[str, Any] | None, accept: Callable[..., Mapping[str, Any]], wt: str | pathlib.Path, claimed: Mapping[str, Any] | None) -> dict[str, Any]:
    """Rerun the acceptance of every finished step and compare it with the claimed PASS/FAIL (None = no claim, no comparison)."""
    rows, blockers = [], []
    steps_state = (state or {}).get("steps") or {}
    for step in plan.get("steps") or []:
        sid = step.get("id")
        if (steps_state.get(sid) or {}).get("status") != "done" or not step.get("acceptance"):
            continue
        actual = bool(accept(step, wt).get("ok"))
        c = (claimed or {}).get(sid) if claimed else None
        if c not in ("PASS", "FAIL"):
            c = None
        match = None if c is None else ((c == "PASS") == actual)
        rows.append({"step": sid, "claimed": c, "actual": actual, "match": match})
        if match is False:
            blockers.append(f"claims: bước {sid} khai {c} nhưng acceptance chạy lại cho {'PASS' if actual else 'FAIL'}")
    return {"ok": not blockers, "rows": rows, "blockers": blockers}
