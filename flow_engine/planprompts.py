"""The LLM-facing prompt contract of the plan runner (audit R2: split out of plan.py).

Pure strings, no imports: plan.py re-exports every name here, so `from flow_engine.plan
import PLAN_PROMPT` and friends keep working unchanged.
"""

PLAN_PROMPT = """You are the planning agent of an automated engineering system. Explore the repository read-only, then reply with ONLY one JSON object, no prose, no code fences:
{{{shape},"steps":[{{"id":"s1","title":"short imperative","reason":"why this step is needed for the goal","deps":[],"files":["relative/paths/this/step/creates/or/edits"],"acceptance":"ONE shell command that exits 0 only if this step is really done (e.g. python3 -m pytest -q tests/test_x.py; always `python3 -m pytest`, never a bare `pytest`), run from the repo root","prompt":"self-contained instructions for the engineer doing this step"}}]}}
Rules: at most {max} steps. Steps that do not depend on each other run in parallel in separate git worktrees, so give them disjoint files. "deps" lists step ids that must finish first. The acceptance command must verify behaviour, not just that a file exists. Stay inside the repo. Every step is done by a cheap hands-on model (searching, reading, writing code and tests, wiring files together); you, the planner, do all the thinking. So each "prompt" must spell out every file, signature, algorithm step and edge case, as many small mechanical operations, never a design choice left open.
{rules}
{ctx}Goal: {goal}"""


STEP_PROMPT = """You are a sub-agent doing ONE step of a larger plan, inside an isolated git worktree (your current directory). Do only this step.
Overall goal: {goal}
{analysis}
Your step [{id}] {title}
Why: {reason}
Files you are expected to touch: {files}
Instructions: {prompt}
Do not rename, move or delete a path, or remove a public function/class other code uses, unless it is in your files list (check callers with Grep first).
Finish the work: no stubs (a function that only passes), no TODO or debug leftovers, no swallowed exceptions, no test without an assertion, no eval/shell=True/SQL built from strings. Do not stop until the change is complete.
{rules}
{deps}The harness runs this acceptance command itself after you, in this directory under bash, with this interpreter: {acceptance}
When finished, reply in 2-4 sentences: what you changed. Do not commit. Do not touch anything outside this directory. When you cite code, write it as file:line "verbatim quote" with the quote copied exactly from that line; a citation the harness cannot find is marked [UNVERIFIED] for the steps after you.
End your reply with one line that is exactly 'CLAIM: PASS' if you believe the acceptance command exits 0 in this directory now, or 'CLAIM: FAIL' if not. The harness compares this line with its own result (claims.machine_check), so it stays."""


EARLIER = "Earlier attempts at this step (do not repeat what failed):"


GATE_RULES = ("The constraints gate fails a step that adds skip, xfail, noqa, type: ignore, nosec or gitleaks:allow markers, that deletes a test file or an assert, "
              "or that leaves a secret in the diff. Do not add any of them. A test file must define test_* functions that hold the asserts: asserts at module level "
              "are not a test and fail the code_verify gate.")


RETRY_PROMPT = """Your step [{id}] {title}: your previous attempt did not pass the automated checks. Your worktree already holds that attempt: fix the failure below; do not re-explore the repository or rewrite what works.
Step: {step}
Acceptance (the harness runs it after you, under bash): {acceptance}
Changes so far:
{changes}
Your previous attempt failed these automated checks. Fix this:
{fb}
{journal}{recipe}{same}{rules}
{reflect}
End your reply with one line that is exactly 'CLAIM: PASS' if you believe the acceptance command exits 0 now, or 'CLAIM: FAIL' if not."""


REFLECT = "First, open your reply with one line 'REFLECTION: <what failed>, <why>, <what I change>'. Then make the fix."


SAME_TWICE = "The same failure happened twice: change your approach, do not repeat the last edit."
