"""A recalled memory keeps its lesson: what learn writes survives recall's cuts on both the MCP and CLI paths."""
import json
import subprocess

import pytest

from flow_engine import bridge


def _learned(monkeypatch, message, result):
    """The text learn hands to the CLI index."""
    seen = []
    monkeypatch.setattr(bridge, "_mcp_call", lambda *a, **k: (False, "", "off"))
    monkeypatch.setattr(bridge, "run_agent", lambda *a, **k: seen.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    bridge.learn("1", message, result)
    return seen[0][-1]


def _recall(monkeypatch, path, items):
    payload = json.dumps([{"content": i} for i in items])
    mcp = (True, {"result": {"content": [{"type": "text", "text": payload}]}}, "") if path == "mcp" else (False, "", "off")
    monkeypatch.setattr(bridge, "_mcp_call", lambda *a, **k: mcp)
    monkeypatch.setattr(bridge, "run_agent", lambda *a, **k: subprocess.CompletedProcess(a, 0, payload, ""))
    monkeypatch.setenv("FLOW_RECALL", "1")
    return bridge.recall("q")


@pytest.fixture(autouse=True)
def _learn_on(monkeypatch):
    monkeypatch.setenv("FLOW_LEARN", "1")


@pytest.mark.parametrize("path", ["mcp", "cli"])
def test_end_of_learned_result_is_recalled(monkeypatch, path):
    item = _learned(monkeypatch, "m" * 400, "r" * 297 + "END")
    assert item in _recall(monkeypatch, path, [item])
    assert len(item) == bridge.ITEM_CHARS


@pytest.mark.parametrize("path", ["mcp", "cli"])
def test_three_full_ascii_items_fit(monkeypatch, path):
    items = [_learned(monkeypatch, c * 150, c * 297 + "END") for c in "abc"]
    out = _recall(monkeypatch, path, items)
    assert all(i in out for i in items)


@pytest.mark.parametrize("path", ["mcp", "cli"])
def test_vietnamese_drops_whole_items_from_the_end(monkeypatch, path):
    items = [_learned(monkeypatch, f"{n} " + "sửa lỗi bộ nhớ " * 20, "đã sửa xong rồi " * 30) for n in (1, 2, 3)]
    out = _recall(monkeypatch, path, items)
    assert len(out.encode()) <= 1500 + 2  # the trailing blank line is outside max_bytes
    assert out.endswith(items[1] + "\n\n") and items[0] in out and "task: 3" not in out
