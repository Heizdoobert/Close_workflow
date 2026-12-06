"""Tests for the multi-model orchestrator routing system."""

from flow_engine import orchestrator


def test_route_planning():
    """Test planning task routes to nemotron-3-ultra."""
    decisions = orchestrator.route_task("plan the new architecture")
    assert len(decisions) >= 1
    assert any(d.task_type == "planning" for d in decisions)
    assert any(d.model == "nvidia/nemotron-3-ultra-550b-a55b" for d in decisions)
    assert any(d.role == "planner" for d in decisions)


def test_route_coding():
    """Test coding task routes to glm-5.3-flash."""
    decisions = orchestrator.route_task("implement a new feature")
    assert len(decisions) >= 1
    assert any(d.task_type == "coding" for d in decisions)
    assert any(d.model == "z-ai/glm-5.3-flash" for d in decisions)
    assert any(d.role == "code" for d in decisions)


def test_route_explanation():
    """Test explanation task routes to mistral-large."""
    decisions = orchestrator.route_task("explain how the system works")
    assert len(decisions) >= 1
    assert any(d.task_type == "explanation" for d in decisions)
    assert any(d.model == "mistralai/mistral-large-4-1t-a52b" for d in decisions)
    assert any(d.role == "writer" for d in decisions)


def test_route_vision():
    """Test vision task routes to nemotron-3.5-super-vl."""
    decisions = orchestrator.route_task("read this diagram and explain it")
    assert len(decisions) >= 1
    assert any(d.task_type in ("vision", "diagram_reading") for d in decisions)
    assert any(d.model == "nvidia/nemotron-3.5-super-vl-120b-a12b" for d in decisions)
    assert any(d.role == "vision" for d in decisions)


def test_route_math_logic():
    """Test math/logic task routes to nemotron-3-nano-omni-reasoning."""
    decisions = orchestrator.route_task("debug the algorithm step by step")
    assert len(decisions) >= 1
    assert any(d.task_type in ("math", "logic", "step_by_step_debugging") for d in decisions)
    assert any(d.model == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning" for d in decisions)
    assert any(d.role == "logic" for d in decisions)


def test_route_chores():
    """Test chores task routes to nemotron-3.5-lightning."""
    decisions = orchestrator.route_task("scan files and run tests")
    assert len(decisions) >= 1
    assert any(d.task_type in ("file_scans", "log_reading", "summaries", "test_running", "chores") for d in decisions)
    assert any(d.model == "nvidia/nemotron-3.5-lightning-30b-a3b" for d in decisions)
    assert any(d.role == "explorer" for d in decisions)


def test_route_hybrid():
    """Test hybrid task returns multiple routing decisions."""
    decisions = orchestrator.route_task("plan the architecture and implement the new feature with tests")
    # Should have both planning and coding
    task_types = {d.task_type for d in decisions}
    assert "planning" in task_types or "agent_coordination" in task_types
    assert "coding" in task_types
    # Should have at least 2 different models
    models = {d.model for d in decisions}
    assert len(models) >= 2


def test_apply_routing_to_env():
    """Test that exports are generated correctly."""
    decisions = orchestrator.route_task("implement a new feature")
    exports = orchestrator.apply_routing_to_env(decisions)
    assert "FLOW_CODE_BACKENDS" in exports
    assert "FLOW_BACKENDS" in exports
    assert "api:openai/z-ai/glm-5.3-flash" in exports["FLOW_CODE_BACKENDS"]


def test_format_routing_decisions():
    """Test formatting output."""
    decisions = orchestrator.route_task("plan a feature")
    output = orchestrator.format_routing_decisions(decisions)
    assert "Routing Decisions" in output
    assert "nvidia/nemotron-3-ultra-550b-a55b" in output


def test_print_shell_exports():
    """Test shell export formatting."""
    exports = {"FLOW_CODE_BACKENDS": "api:openai/z-ai/glm-5.3-flash"}
    output = orchestrator.print_shell_exports(exports)
    assert "export FLOW_CODE_BACKENDS" in output
    assert "api:openai/z-ai/glm-5.3-flash" in output
    assert "Verify with: flow-task doctor" in output


def test_route_and_export():
    """Test main entry point."""
    decisions, exports = orchestrator.route_and_export("plan a feature")
    assert len(decisions) >= 1
    assert "FLOW_DEFAULT_BACKEND" in exports
    assert "FLOW_BACKENDS" in exports


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])