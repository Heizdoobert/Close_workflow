"""Eligibility for a concrete, single-parent Git commit on a plan's base."""
import hashlib
import os
import re
import subprocess

from flow_engine import method, sandbox


def inspect(plan, commit):
    """Return immutable approval evidence, or None when manual approval is required."""
    if os.environ.get("FLOW_SHIP", "1") != "1":
        return None
    base = plan["base"]
    if not all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid or "") for oid in (base, commit)):
        return None

    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=plan["repo"], stderr=subprocess.PIPE)

    try:
        if git("rev-parse", "HEAD").decode().strip() != base or git("status", "--porcelain", "--untracked-files=all", "-z"):
            return None
        if git("for-each-ref", "--format=%(refname)", "refs/replace/"):
            return None
        if git("rev-list", "--parents", "-n1", commit).decode().split() != [commit, base]:
            return None
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none"]
        stats = git(*args, "--numstat", "-z", base, commit, "--").split(b"\0")[:-1]
        if not 1 <= len(stats) <= 2:
            return None
        files, lines = [], 0
        for row in stats:
            added, removed, raw = row.split(b"\t", 2)
            path = raw.decode()
            if not re.fullmatch(r"[\w./ -]+", path) or {"redis", "flow_engine", "tests"} & set(path.casefold().split("/")):
                return None
            if not added.isdigit() or not removed.isdigit():
                return None
            lines += int(added) + int(removed)
            files.append(path)
        modes = git(*args, "--raw", "-z", base, commit, "--").split(b"\0")[:-1:2]
        for header in modes:
            old, new = header.lstrip(b":").split()[:2]
            if {old, new} - {b"000000", b"100644", b"100755"} or old != new and b"000000" not in (old, new):
                return None
        patch = git(*args, "--full-index", "--binary", base, commit, "--")
        if not method.is_small(files, lines, patch.decode()) or b"\0" in patch:
            return None
        declared = {p for step in plan["steps"] for p in step["files"]}
        if set(files) != declared:
            return None
        # A patch approval must not additionally authorize arbitrary planner-written shell.
        names = git("ls-tree", "-r", "--name-only", "-z", commit).split(b"\0")
        has_tests = any(name.startswith(b"tests/") or name.endswith(b"_test.py") or
                        (name.endswith(b".py") and name.rsplit(b"/", 1)[-1].startswith(b"test_")) for name in names)
        confined = os.environ.get("FLOW_GATE_SANDBOX") != "0" and sandbox.available() == "bwrap"
        if has_tests and not confined:
            return None
        for step in plan["steps"]:
            command = step["acceptance"]
            safe_tests = {"test -f " + f for f in step["files"] if re.fullmatch(r"[\w./-]+", f)}
            if confined and re.fullmatch(r"python3? -m pytest(?: -q)?(?: [\w./-]+)*", command):
                continue
            if command not in safe_tests | {"git diff --check HEAD^ HEAD"}:
                return None
        return {"base": base, "commit": commit, "sha256": hashlib.sha256(patch).hexdigest()}
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
