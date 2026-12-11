"""Process the 17 stuck opencode tasks directly (no listener needed).
Uses engine.execute() which runs the task through the configured backend chain.
With blank model config, execute() falls back to claude:haiku.
"""
import os
import time
from pathlib import Path

from flow_engine import engine

os.environ.setdefault("FLOW_ASK_USER", "0")  # automation: no interactive confirm

incoming = Path("incoming_tasks")
pending = sorted(incoming.glob("*.txt"))
print(f"pending tasks: {len(pending)}")

done, failed = 0, 0
for f in pending:
    tid = f.stem
    try:
        message = f.read_text(encoding="utf-8")
    except OSError as e:
        print(f"SKIP {tid}: cannot read: {e}")
        continue
    if not message.strip():
        print(f"SKIP {tid}: empty message")
        f.unlink()
        continue
    t0 = time.time()
    try:
        ok, rec = engine.execute(tid, message)
    except Exception as e:
        ok, rec = False, {"error": f"{type(e).__name__}: {e}"}
    dt = int((time.time() - t0) * 1000)
    status = rec.get("status", "?")
    err = (rec.get("error") or "")[:80]
    model = rec.get("model", "?")
    print(f"{'OK ' if ok else 'FAIL'} {tid} [{status}] model={model} {dt}ms err={err}")
    # move to processed/failed like the listener would
    dest = incoming / ("processed" if ok else "failed")
    dest.mkdir(parents=True, exist_ok=True)
    import shutil
    stamp = time.strftime("%Y%m%d_%H%M%S")
    shutil.move(str(f), str(dest / f"{stamp}_{tid}.txt"))
    if ok:
        done += 1
    else:
        failed += 1

print(f"\nDONE: {done} ok, {failed} failed")