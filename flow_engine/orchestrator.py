"""Multi-Model Orchestration and Task Routing System.

Routes tasks to the most capable NVIDIA model based on task type.
Uses session-only environment variable overrides (FLOW_BACKENDS, FLOW_CODE_BACKENDS, FLOW_EXPLORER_BACKENDS)
so the main .env / config.toml are never modified.
"""

from __future__ import annotations
import os
from dataclasses import dataclass
from typing import Literal

# ─── Routing Table (hard-coded per user specification) ───
# Task Type -> Model Mapping
ROUTING_TABLE: dict[str, str] = {
    "planning": "nvidia/nemotron-3-ultra-550b-a55b",
    "agent_coordination": "nvidia/nemotron-3-ultra-550b-a55b",
    "hard_audits": "nvidia/nemotron-3-ultra-550b-a55b",
    "coding": "z-ai/glm-5.3-flash",
    "worker_agent": "z-ai/glm-5.3-flash",
    "explanation": "mistralai/mistral-large-4-1t-a52b",
    "learning": "mistralai/mistral-large-4-1t-a52b",
    "long_form_writing": "mistralai/mistral-large-4-1t-a52b",
    "vision": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "diagram_reading": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "ui_reading": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "math": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "logic": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "step_by_step_debugging": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "chores": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "file_scans": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "log_reading": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "summaries": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "test_running": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "image_long_text": "minimaxai/minimax-m3.1-flash",
}

# Model strengths / latency reference (informational)
MODEL_INFO: dict[str, dict] = {
    "nvidia/nemotron-3-ultra-550b-a55b": {"latency_s": 0.7, "strength": "largest, best for planning/audits"},
    "z-ai/glm-5.3-flash": {"latency_s": 0.6, "strength": "fast, strong tool calling & coding"},
    "mistralai/mistral-large-4-1t-a52b": {"latency_s": None, "strength": "coherent expression, broad knowledge"},
    "nvidia/nemotron-3.5-super-vl-120b-a12b": {"latency_s": 0.4, "strength": "fastest vision"},
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning": {"latency_s": None, "strength": "step-by-step reasoning"},
    "nvidia/nemotron-3.5-lightning-30b-a3b": {"latency_s": None, "strength": "cheap & fast, simple tasks"},
    "nvidia/nemotron-3.5-bolt-e4b": {"latency_s": None, "strength": "cheap & fast alternative"},
    "minimaxai/minimax-m3.1-flash": {"latency_s": 6.8, "strength": "vision + long text, slow"},
}

# ─── Role → Task Type groups (maps FLOW engine roles to our routing) ───
ROLE_TASK_MAP: dict[str, list[str]] = {
    "planner": ["planning", "agent_coordination", "hard_audits"],
    "code": ["coding", "worker_agent"],
    "explorer": ["file_scans", "log_reading", "summaries", "test_running", "chores"],
    "logic": ["math", "logic", "step_by_step_debugging"],
    "vision": ["vision", "diagram_reading", "ui_reading", "image_long_text"],
    "writer": ["explanation", "learning", "long_form_writing"],
}


@dataclass(frozen=True)
class RoutingDecision:
    """Result of routing analysis."""
    task_type: str
    model: str
    role: str
    reasoning: str
    latency_s: float | None = None


def classify_task(user_request: str) -> list[str]:
    """Heuristic classification of user request into task types.
    Returns list of matching task types (can be multiple for hybrid tasks).
    """
    text = user_request.lower()
    matches: list[str] = []

    # Planning / coordination keywords
    if any(kw in text for kw in ["plan", "strateg", "architect", "design system", "roadmap", "coordinate", "orchestrat", "audit", "review all", "hard audit"]):
        matches.extend(["planning", "agent_coordination"])

    # Coding / implementation
    if any(kw in text for kw in ["code", "implement", "build", "develop", "write function", "write class", "refactor", "fix bug", "patch", "script", "tool", "cli", "api", "database", "schema", "migration"]):
        matches.append("coding")

    # Explanation / learning / writing
    if any(kw in text for kw in ["explain", "how does", "what is", "learn", "tutorial", "guide", "document", "write", "article", "blog", "summary", "summarize", "long-form", "essay"]):
        matches.extend(["explanation", "learning", "long_form_writing"])

    # Vision / image / diagram
    if any(kw in text for kw in ["image", "diagram", "screenshot", "chart", "graph", "visual", "ui", "interface", "mockup", "wireframe", "draw", "render", "read image"]):
        matches.extend(["vision", "diagram_reading", "ui_reading"])

    # Math / logic / debugging
    if any(kw in text for kw in ["math", "calculate", "compute", "algorithm", "logic", "proof", "debug", "trace", "step by step", "reasoning", "solve"]):
        matches.extend(["math", "logic", "step_by_step_debugging"])

    # Chores / simple tasks
    if any(kw in text for kw in ["scan", "list files", "find", "grep", "search", "log", "tail", "cat", "summary", "run test", "pytest", "lint", "format", "cleanup"]):
        matches.extend(["file_scans", "log_reading", "summaries", "test_running", "chores"])

    # Image + long text (special case)
    if any(kw in text for kw in ["pdf", "long document", "long text", "book", "paper", "report with images"]):
        matches.append("image_long_text")

    # Deduplicate while preserving order
    seen = set()
    return [m for m in matches if not (m in seen or seen.add(m))]


def route_task(user_request: str) -> list[RoutingDecision]:
    """Analyze request and return routing decisions for each detected task type.
    For hybrid tasks, returns multiple decisions (one per task type).
    """
    task_types = classify_task(user_request)

    # If nothing matched, default to coding (general purpose)
    if not task_types:
        task_types = ["coding"]

    decisions = []
    for tt in task_types:
        model = ROUTING_TABLE.get(tt)
        if not model:
            continue

        # Find which role this task type belongs to
        role = next((r for r, types in ROLE_TASK_MAP.items() if tt in types), "code")

        latency = MODEL_INFO.get(model, {}).get("latency_s")

        decisions.append(RoutingDecision(
            task_type=tt,
            model=model,
            role=role,
            reasoning=f"Task classified as '{tt}' → routed to {model} ({MODEL_INFO[model]['strength']})",
            latency_s=latency,
        ))

    return decisions


def format_routing_decisions(decisions: list[RoutingDecision]) -> str:
    """Format routing decisions for display."""
    if not decisions:
        return "No routing decisions."

    lines = ["**Routing Decisions:**"]
    for i, d in enumerate(decisions, 1):
        lines.append(f"{i}. **Task Type:** {d.task_type}")
        lines.append(f"   **Model:** {d.model}")
        lines.append(f"   **FLOW Role:** {d.role}")
        lines.append(f"   **Reasoning:** {d.reasoning}")
        if d.latency_s:
            lines.append(f"   **Est. Latency:** {d.latency_s}s")
    return "\n".join(lines)


def apply_routing_to_env(decisions: list[RoutingDecision]) -> dict[str, str]:
    """Generate shell export commands to apply routing via session-only env vars.
    Does NOT modify .env or config.toml — only returns exports for current shell session.
    """
    exports: dict[str, str] = {}

    # Group by role and build chain per role
    role_models: dict[str, list[str]] = {}
    for d in decisions:
        role_models.setdefault(d.role, []).append(d.model)

    for role, models in role_models.items():
        # Deduplicate while preserving order
        seen = set()
        unique = [m for m in models if not (m in seen or seen.add(m))]
        chain = ",".join(f"api:openai/{m}" for m in unique)

        if role == "planner":
            exports["FLOW_DEFAULT_BACKEND"] = chain
        elif role == "code":
            exports["FLOW_CODE_BACKENDS"] = chain
        elif role == "explorer":
            exports["FLOW_EXPLORER_BACKENDS"] = chain
        elif role == "logic":
            # Logic role uses code chain by default; could add FLOW_LOGIC_BACKENDS if needed
            exports.setdefault("FLOW_CODE_BACKENDS", chain)
        elif role == "vision":
            exports.setdefault("FLOW_CODE_BACKENDS", chain)  # vision tasks often run as code steps
        elif role == "writer":
            exports.setdefault("FLOW_DEFAULT_BACKEND", chain)

    # Always set global backends as fallback
    all_models = []
    for d in decisions:
        if d.model not in all_models:
            all_models.append(d.model)
    if all_models:
        exports["FLOW_BACKENDS"] = ",".join(f"api:openai/{m}" for m in all_models)

    return exports


def print_shell_exports(exports: dict[str, str]) -> str:
    """Format exports as shell commands."""
    if not exports:
        return "# No exports needed"
    lines = ["# Apply in current shell session (does NOT modify .env or config.toml):"]
    for k, v in exports.items():
        lines.append(f"export {k}={v}")
    lines.append("")
    lines.append("# Verify with: flow-task doctor")
    return "\n".join(lines)


def route_and_export(user_request: str) -> tuple[list[RoutingDecision], dict[str, str]]:
    """Main entry point: classify, route, and generate exports."""
    decisions = route_task(user_request)
    exports = apply_routing_to_env(decisions)
    return decisions, exports


# ─── CLI helper ───
if __name__ == "__main__":
    import sys
    request = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else input("Task description: ")
    decisions, exports = route_and_export(request)
    print(format_routing_decisions(decisions))
    print()
    print(print_shell_exports(exports))