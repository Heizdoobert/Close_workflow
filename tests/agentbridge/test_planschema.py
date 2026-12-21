"""B2-T1 plan schema tests (spec 5.1, P16, Q1). Run as the current user."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from planfix import mkplan, pol

from flow_engine.agentbridge.planschema import (
    MAX_PLAN_BYTES,
    Plan,
    PlanError,
    Policy,
    sha256_hex,
    validate_plan,
)

R = "/var/lib/agent-bridge/reports/"


def _i(p: str) -> Dict[str, object]:
    return {"steps.0.inputs": [{"path": p, "sha256": "a" * 64}]}


def _code(raw: bytes, policy: Policy) -> str:
    with pytest.raises(PlanError) as e:
        validate_plan(raw, policy)
    return e.value.code


def test_valid_plan(tmp_path: Path) -> None:
    raw = mkplan(
        {
            "steps.0.inputs": [{"path": R + "a/b.md", "sha256": "b" * 64}],
            "steps.0.secrets": ["TOK"],
        }
    )
    p = validate_plan(raw, pol(tmp_path, secrets=True))
    assert isinstance(p, Plan)
    assert p.sha256 == sha256_hex(raw)
    assert p.steps[0].inputs == ((R + "a/b.md", "b" * 64),)
    assert p.steps[0].secrets == ("TOK",)
    assert p.steps[0].depends_on == ()


CASES: List[Tuple[Dict[str, object], str]] = [
    ({"steps.0.id": "../x"}, "BAD_ID"),
    ({"steps.0.target_branch": "agent/demo/../x"}, "BAD_BRANCH"),
    (_i("/etc/passwd"), "BAD_INPUT_PATH"),
    (_i(R + "../plans/x"), "BAD_INPUT_PATH"),
    (_i(R), "BAD_INPUT_PATH"),
    (_i(R + "a\x00b"), "BAD_INPUT_PATH"),
    (_i(R + "a\nb"), "BAD_INPUT_PATH"),
    ({"steps.0.inputs": [{"path": R + "a", "sha256": "A" * 64}]}, "BAD_SHA"),
    ({"steps.0.secrets": ["claude_token"]}, "BAD_SECRET_NAME"),
    ({"steps.0.secrets": ["Claude_Token"]}, "BAD_SECRET_NAME"),
    ({"steps.0.secrets": ["lower"]}, "BAD_SECRET_NAME"),
    ({"repo": "Other"}, "BAD_REPO"),
    ({"repo": "../Close_workflow"}, "BAD_REPO"),
    ({"steps.0.secrets": ["TOK"]}, "SECRETS_DISABLED"),
    ({"steps.0.inputs": [{"from_step": "a", "file": "report.md"}]}, "PLAN_SCHEMA"),
    ({"extra": 1}, "PLAN_SCHEMA"),
    ({"plan_version": 2}, "PLAN_SCHEMA"),
    ({"plan_version": True}, "PLAN_SCHEMA"),
    ({"steps.0.job_id": "x"}, "PLAN_SCHEMA"),
    ({"title": ""}, "PLAN_SCHEMA"),
    ({"steps": []}, "PLAN_SCHEMA"),
    ({"steps.0.depends_on": "s1"}, "PLAN_SCHEMA"),
    ({"steps.0.secrets": ["TOK", "TOK"]}, "PLAN_SCHEMA"),
    ({"steps.0.secrets": [1]}, "PLAN_SCHEMA"),
    ({"steps.0.id": ["x"]}, "PLAN_SCHEMA"),
    ({"steps.0.depends_on": [["x"]]}, "PLAN_SCHEMA"),
    ({"steps": ["x"]}, "PLAN_SCHEMA"),
    ({"steps.0.token_budget": True}, "BAD_BUDGET"),
    ({"steps.0.token_budget": 0}, "BAD_BUDGET"),
    ({"steps.0.wall_time": -1}, "BAD_BUDGET"),
    ({"steps.0.max_children": 1.0}, "BAD_BUDGET"),
    ({"steps.0.token_budget": "5"}, "BAD_BUDGET"),
    ({"steps.0.brief": "JOB: a\nJOB: b\nDELIVERABLE: c"}, "BAD_BRIEF"),
    ({"steps.0.brief": "JOB: a"}, "BAD_BRIEF"),
    ({"steps.0.brief": "DELIVERABLE: a\nDELIVERABLE: b\nJOB: c"}, "BAD_BRIEF"),
    ({"steps.0.model": "gpt"}, "BAD_MODEL"),
    ({"base_commit": "A" * 40}, "BAD_SHA"),
    ({"base_commit": "a" * 7}, "BAD_SHA"),
    ({"steps.0.id": "s1\n", "steps.0.target_branch": "agent/demo/s1\n"}, "BAD_ID"),
    ({"plan_id": "Demo"}, "BAD_ID"),
    ({"steps.0.depends_on": ["s1"]}, "BAD_DAG"),
    ({"steps.0.depends_on": ["nope"]}, "BAD_DAG"),
]


@pytest.mark.parametrize("patch,code", CASES)
def test_rejects(tmp_path: Path, patch: Dict[str, object], code: str) -> None:
    assert _code(mkplan(patch), pol(tmp_path)) == code


def test_secrets_ok_and_flag_variants(tmp_path: Path) -> None:
    raw = mkplan({"steps.0.secrets": ["TOK"]})
    assert validate_plan(raw, pol(tmp_path, secrets=True)).steps[0].secrets == ("TOK",)
    good = pol(tmp_path, secrets=True)
    bad_owner = Policy(good.repos_list, good.secrets_flag, os.getuid() + 1)
    assert _code(raw, bad_owner) == "SECRETS_DISABLED"
    good.secrets_flag.chmod(0o664)
    assert _code(raw, good) == "SECRETS_DISABLED"


def test_flag_symlink_is_disabled(tmp_path: Path) -> None:
    p = pol(tmp_path, secrets=True)
    real = p.secrets_flag.with_name("real")
    p.secrets_flag.rename(real)
    p.secrets_flag.symlink_to(real)
    assert _code(mkplan({"steps.0.secrets": ["TOK"]}), p) == "SECRETS_DISABLED"


def test_claude_token_still_rejected_with_flag(tmp_path: Path) -> None:
    raw = mkplan({"steps.0.secrets": ["claude_token"]})
    assert _code(raw, pol(tmp_path, secrets=True)) == "BAD_SECRET_NAME"


def test_missing_repos_list(tmp_path: Path) -> None:
    p = pol(tmp_path)
    p.repos_list.unlink()
    assert _code(mkplan(), p) == "BAD_REPO"


def test_repos_list_comments_and_blanks(tmp_path: Path) -> None:
    p = pol(tmp_path)
    p.repos_list.write_text("# c\n\n  Close_workflow  \n")
    assert validate_plan(mkplan(), p).repo == "Close_workflow"


def test_cycle_and_dependency(tmp_path: Path) -> None:
    s2 = {
        **json.loads(mkplan())["steps"][0],
        "id": "s2",
        "target_branch": "agent/demo/s2",
    }
    s1 = json.loads(mkplan())["steps"][0]
    ok = mkplan({"steps": [{**s1}, {**s2, "depends_on": ["s1"]}]})
    assert validate_plan(ok, pol(tmp_path)).steps[1].depends_on == ("s1",)
    cyc = mkplan({"steps": [{**s1, "depends_on": ["s2"]}, {**s2, "depends_on": ["s1"]}]})
    assert _code(cyc, pol(tmp_path)) == "BAD_DAG"
    dup = mkplan({"steps": [{**s1}, {**s1}]})
    assert _code(dup, pol(tmp_path)) == "BAD_ID"


def test_size_and_encoding(tmp_path: Path) -> None:
    p = pol(tmp_path)
    assert _code(b" " * (MAX_PLAN_BYTES + 1), p) == "PLAN_TOO_LARGE"
    assert _code(b"\xff\xfe{}", p) == "PLAN_UTF8"
    assert _code(b"{not json", p) == "PLAN_JSON"
    assert _code(b'{"a": 1, "a": 2}', p) == "PLAN_JSON"
    assert _code(b'{"plan_version": NaN}', p) == "PLAN_JSON"
    assert _code(b"[" * 100000, p) == "PLAN_JSON"
    assert _code(b"[]", p) == "PLAN_SCHEMA"
    assert _code(b"", p) == "PLAN_JSON"


def test_uppercase_claude_token_rejected_with_flag(tmp_path: Path) -> None:
    raw = mkplan({"steps.0.secrets": ["CLAUDE_TOKEN"]})
    assert _code(raw, pol(tmp_path, secrets=True)) == "BAD_SECRET_NAME"


def test_flag_directory_is_disabled(tmp_path: Path) -> None:
    p = pol(tmp_path)
    p.secrets_flag.mkdir(mode=0o755)
    p.secrets_flag.chmod(0o755)
    assert _code(mkplan({"steps.0.secrets": ["TOK"]}), p) == "SECRETS_DISABLED"


def test_input_path_is_only_the_prefix(tmp_path: Path) -> None:
    raw = mkplan({"steps.0.inputs": [{"path": R, "sha256": "a" * 64}]})
    assert _code(raw, pol(tmp_path)) == "BAD_INPUT_PATH"


def test_exact_size_limit_accepted(tmp_path: Path) -> None:
    pad = len(mkplan({"title": ""}))
    raw = mkplan({"title": "t" * (MAX_PLAN_BYTES - pad)})
    assert len(raw) == MAX_PLAN_BYTES
    assert validate_plan(raw, pol(tmp_path)).sha256 == sha256_hex(raw)
    assert _code(mkplan({"title": "t" * (MAX_PLAN_BYTES - pad + 1)}), pol(tmp_path)) == (
        "PLAN_TOO_LARGE"
    )
