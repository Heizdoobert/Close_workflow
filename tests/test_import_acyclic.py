"""The flow_engine package must stay import-acyclic (audit 2026-12-10, C3).

Before C3 the package had 12 import cycles (e.g. engine->backup->engine, agents<->api,
engine->gate->sandbox->engine, engine<->plan). C3 broke them with leaf modules and
call-time seams; this test is the standing guard: it builds the module import graph
from the AST — top-level AND in-function (lazy) imports, including multi-line import
blocks — and asserts no strongly connected component has more than one module.

Run as part of the normal suite: no new dependency needed (AST + stdlib only).
"""

import ast
import os

PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "flow_engine")


def _modules():
    return {f[:-3] for f in os.listdir(PKG) if f.endswith(".py")}


def _edges(mods):
    """module -> set of flow_engine modules it imports (anywhere in the file, top-level or lazy)."""
    edges = {}
    for name in mods:
        tree = ast.parse(open(os.path.join(PKG, name + ".py"), encoding="utf-8").read())
        targets = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                mod = node.module or ""
                if mod == "flow_engine":
                    targets.update(a.name.split(".")[0] for a in node.names)
                elif mod.startswith("flow_engine."):
                    targets.add(mod.split(".", 1)[1].split(".")[0])
            elif isinstance(node, ast.Import):
                targets.update(a.name.split(".")[1].split(".")[0] for a in node.names if a.name.startswith("flow_engine."))
        edges[name] = {t for t in targets if t in mods and t != name}
    return edges


def _sccs(adj):
    """Tarjan strongly connected components."""
    index_c = [0]
    stack, on = [], set()
    idx, low, sccs = {}, {}, []

    def strong(v):
        work = [(v, iter(adj[v]))]
        idx[v] = low[v] = index_c[0]
        index_c[0] += 1
        stack.append(v)
        on.add(v)
        while work:
            node, it = work[-1]
            moved = False
            for w in it:
                if w not in idx:
                    idx[w] = low[w] = index_c[0]
                    index_c[0] += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(adj.get(w, set()))))
                    moved = True
                    break
                if w in on:
                    low[node] = min(low[node], idx[w])
            if moved:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == idx[node]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                sccs.append(comp)

    for v in adj:
        if v not in idx:
            strong(v)
    return sccs


def test_flow_engine_import_graph_is_acyclic():
    edges = _edges(_modules())
    cycles = [sorted(c) for c in _sccs(edges) if len(c) > 1]
    assert not cycles, "import cycle(s) in flow_engine: " + "; ".join(" <-> ".join(c) for c in cycles)


def test_c3_edges_stay_cut():
    """The specific edges audit C3 removed must not come back (they are the ones that closed cycles)."""
    edges = _edges(_modules())
    cut = [
        ("backup", "engine"),
        ("notify", "engine"),
        ("agents", "engine"),
        ("api", "agents"),
        ("api", "engine"),
        ("sandbox", "engine"),
        ("journal", "plan"),
        ("interview", "plan"),
        ("engine", "plan"),
    ]
    back = [f"{a} -> {b}" for a, b in cut if b in edges.get(a, set())]
    assert not back, "audit C3 edges are back: " + ", ".join(back)
