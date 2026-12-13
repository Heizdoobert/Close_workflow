"""A1: the step prompt no longer asks the agent to run the tests itself; it names what the constraints gate rejects and keeps the CLAIM line."""

from flow_engine import plan, planprompts


def test_step_prompt_does_not_ask_the_agent_to_run_the_tests_itself():
    assert "verify your own work" not in planprompts.STEP_PROMPT
    assert "Do not stop until the change is complete." in planprompts.STEP_PROMPT


def test_step_prompt_names_what_the_constraints_gate_rejects():
    assert "{rules}" in planprompts.STEP_PROMPT  # filled with GATE_RULES by plan.do_step
    for rule in ("skip", "xfail", "noqa", "type: ignore", "nosec", "gitleaks:allow", "deletes a test file", "an assert"):
        assert rule in planprompts.GATE_RULES, rule


def test_gate_rules_say_tests_must_be_functions_not_module_level_asserts():
    """Found in the AFTER selftest: 3 of 3 steps wrote module-level asserts and failed code_verify on attempt 1 (audit.verify: a test file defines no test)."""
    assert "test_* functions" in planprompts.GATE_RULES and "module level" in planprompts.GATE_RULES


def test_step_prompt_keeps_the_claim_line_because_the_harness_reads_it():
    assert "CLAIM: PASS" in planprompts.STEP_PROMPT or "CLAIM: PASS" in planprompts.RETRY_PROMPT
    assert plan._claim("done\nCLAIM: PASS") == "PASS"  # plan.py consumes it (claims.machine_check compares it)
