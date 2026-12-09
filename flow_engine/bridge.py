"""Link to the Agent_system package (`agent-system` CLI): recall before a task, learn after it. Always optional. Thin wrappers over BridgeClient, keeping the historical module-level names and the `flow-gate:` recipe-key convention."""

from flow_engine.bridge_client import ABS_PATH, BridgeClient, Result, discover_agent_system, local

__all__ = ["ABS_PATH", "Result", "agent_system", "get_recipe", "learn", "local", "recall", "record_recipe", "run_agent"]


def _bridge_runner(args, cwd=None, timeout=None):
    """Execution seam for _client: a monkeypatched bridge.run_agent wins (existing tests patch it), otherwise the client's own subprocess path runs the CLI."""
    current = globals().get("run_agent")
    if current is not None and current is not _ORIGINAL_RUN_AGENT:
        return current(*args, cwd=cwd, timeout=timeout)
    return _client._subprocess_once(args, cwd=cwd, timeout=timeout)


def _bridge_agent_system_resolver():
    """Discovery seam for _client: a monkeypatched bridge.agent_system wins (existing tests patch it), otherwise the client's discovery runs."""
    current = globals().get("agent_system")
    if current is not None and current is not _ORIGINAL_AGENT_SYSTEM:
        return current()
    return discover_agent_system()


_client = BridgeClient(runner=_bridge_runner, agent_system_resolver=_bridge_agent_system_resolver)


def agent_system():
    """Find agent-system next to this interpreter (shared venv) or on PATH."""
    return _client.agent_system()


def run_agent(*args, cwd=None, timeout=60):
    return _client.run_agent(*args, cwd=cwd, timeout=timeout)


_ORIGINAL_AGENT_SYSTEM = agent_system
_ORIGINAL_RUN_AGENT = run_agent


def recall(message, max_bytes=1200, root=None):
    """Prior insights relevant to the task, as a short prompt prefix ('' when nothing useful). Insights naming paths outside `root` (default FLOW_WORKDIR or cwd) are dropped."""
    return _client.recall(message, max_bytes=max_bytes, root=root).data


def learn(task_id, message, result):
    """Index a finished task so the next recall can find it."""
    _client.learn(task_id, message, result)


def record_recipe(names, text):
    _client.record_recipe(f"flow-gate:{names}", text)


def get_recipe(names):
    """Stored fix for an earlier failure with the same gate names ('' when none)."""
    return _client.get_recipe(f"flow-gate:{names}").data
