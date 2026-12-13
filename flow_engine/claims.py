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

from flow_engine.secrets import redact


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
    if not rel or "\\" in rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    if ".." in pathlib.PurePosixPath(rel).parts:
        return None
    candidate = pathlib.Path(root) / rel
    if not candidate.is_file():
        return None
    real = os.path.realpath(candidate)
    base = os.path.realpath(root)
    try:
        if os.path.commonpath([real, base]) != base:
            return None
    except ValueError:
        return None
    return pathlib.Path(real)


CITE = re.compile(r"(?<![\w/.:-])((?:[\w.-]+/)*[\w.-]+\.(?:py|sh|js|ts|tsx|json|toml|ya?ml|md|txt|cfg|ini|html|css|go|rs|java|rb|php)):(\d+)\b")
# a citation as agents write it: file:line "verbatim quote". The quote is optional; a citation without one is never verified.
# The path may be absolute and may hold backslashes or ".." so a citation the harness cannot attribute exactly is still matched
# (and then tagged), never read as a bare name. The closing quote must end the citation: `"x = "1""` is not the quote `x = `.
CITE_EXT = r"py|sh|bash|zsh|ps1|js|mjs|cjs|ts|tsx|jsx|vue|svelte|json|toml|ya?ml|md|rst|txt|csv|tsv|xml|proto|cfg|ini|gradle|tf|html|css|scss|less|sql|go|rs|java|kt|kts|scala|swift|dart|rb|php|cs|cpp|cc|c|h|hpp|lua|pl|ex|exs|zig|sol"
# a drive letter (C:\x, C:/x) and an absolute path are matched too; inside_root then decides, so an absolute Windows path is unverified
CITE_REF = re.compile(r"(?<![\w/.:\\-])((?:[A-Za-z]:)?/?(?:[\w.\\-]+[/\\])*(?:[\w.\\-]+\.(?i:" + CITE_EXT + r")|(?i:Dockerfile|Makefile))):(\d+)\b"
                      r"""(?:\s+["“`]([^"”`\n]{3,200})["”`](?=[\s.,;:)\]]|$))?""")


def _relative(root: str | pathlib.Path, file: str) -> str:
    """An absolute path under root as a path relative to root (lexically); anything else unchanged, so inside_root decides it."""
    if not file.startswith("/"):
        return file
    for base in {os.path.abspath(root), os.path.realpath(root)}:
        rel = os.path.relpath(file, base)
        if not os.path.isabs(rel) and rel != ".." and not rel.startswith(".." + os.sep):
            return rel
    return file


def verified_line(root: str | pathlib.Path, file: Any, quote: Any, want: int = 0, cache: dict[str, list[str]] | None = None) -> int | None:
    """The line of file (under root) where quote appears verbatim, the hit nearest to want; None when the file is not a real file inside root,
    cannot be read, or the quote is not in it. cache maps a real path to its lines, so one file is read once per caller."""
    quote = _s(quote)
    if len(quote) < 3:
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
    citations: list[Citation]
    shown: int  # how many citations (in order) fit inside the summary; the rest are listed after it


HANDOFF_SUMMARY = 500


def _scan(text: str, wt: str | pathlib.Path) -> list[tuple[re.Match[str], bool, int, str]]:
    """Each citation in text with its verdict, in order: (match, verified, line, quote)."""
    cache: dict[str, list[str]] = {}
    out = []
    for m in CITE_REF.finditer(text):
        want = int(m.group(2)) if len(m.group(2)) < 10 else 0
        quote = m.group(3) or ""
        n = verified_line(wt, m.group(1), quote, want, cache) if quote else None
        out.append((m, n is not None, n if n is not None else want, quote))
    return out


def _render(text: str, wt: str | pathlib.Path) -> tuple[str, list[Citation], list[int]]:
    """One pass over the RAW text. Citations are matched and verified on the raw text; the rendered text is built from the same spans:
    the text between citations is redacted, each citation is redacted and tagged in place. Returns (rendered, citations, rendered end of each)."""
    out: list[str] = []
    last, length = 0, 0
    ends: list[int] = []
    cites: list[Citation] = []
    for m, ok, line, quote in _scan(text, wt):
        before, cite = redact(text[last:m.start()]), redact(m.group(0)) + ("" if ok else " [UNVERIFIED]")
        out += [before, cite]
        length += len(before) + len(cite)
        ends.append(length)
        cites.append({"file": redact(m.group(1)), "line": line, "quote": redact(quote), "verified": ok})
        last = m.end()
    tail = redact(text[last:])
    return "".join(out) + tail, cites, ends


def build_handoff(step: str, text: str, wt: str | pathlib.Path) -> Handoff:
    """What a finished step hands to the steps that depend on it: the redacted summary with each unverified citation tagged in place
    (cut to HANDOFF_SUMMARY characters), and every citation with its verdict. shown counts the citations that fit in the cut summary."""
    rendered, cites, ends = _render(_s(text).strip(), wt)
    return {"step": _s(step), "summary": rendered[:HANDOFF_SUMMARY], "citations": cites,
            "shown": sum(1 for e in ends if e <= HANDOFF_SUMMARY)}


def render_handoff(h: Handoff) -> str:
    """The summary as stored, plus a line for each citation that did not fit in the cut summary. Nothing is dropped.
    Tolerates a record written before `shown` existed (every citation counts as shown) or with no citations, and redacts again
    at render time: a summary stored by an older build was not redacted."""
    cites: list[Citation] = [c for c in (h.get("citations") or []) if isinstance(c, dict)]
    summary = _s(h.get("summary"))
    if "shown" in h:  # a current record: the summary already carries its tags
        shown = int(h["shown"])
        summary = redact(summary)
    else:  # written before `shown`: the summary is raw, so the tags are paired with the citations in order, as the old renderer did
        out, last = [], 0
        matches = list(CITE_REF.finditer(summary))
        for i, m in enumerate(matches):
            out.append(redact(summary[last:m.end()]))
            if i < len(cites) and not cites[i].get("verified"):
                out.append(" [UNVERIFIED]")
            last = m.end()
        out.append(redact(summary[last:]))
        summary, shown = "".join(out), len(matches)
    tail = [f"- {redact(c['file'])}:{c['line']}" + (f' "{redact(c["quote"])}"' if c["quote"] else "") + ("" if c["verified"] else " [UNVERIFIED]")
            for c in cites[shown:]]
    return summary + ("\n" + "\n".join(tail) if tail else "")


def tag_citations(text: str, wt: str | pathlib.Path) -> str:
    """Free text (a reflection), redacted, with ` [UNVERIFIED]` after each citation that is not a verbatim line of the file in wt."""
    return _render(_s(text), wt)[0]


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
