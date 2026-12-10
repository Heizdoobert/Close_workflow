"""Check .listener.lock holder and report; optionally start listener if free."""
import fcntl
import os
import sys
from pathlib import Path

ROOT = Path("/home/alexheiz/Pixi Projects/Close_workflow")
lock_path = ROOT / ".listener.lock"
target = os.stat(lock_path).st_ino
me = os.getpid()

# 1) who holds the flock?
hits = []
for p in Path("/proc").iterdir():
    if not p.name.isdigit():
        continue
    pid = int(p.name)
    if pid == me:
        continue
    try:
        for name in os.listdir(p / "fd"):
            try:
                if os.stat(p / "fd" / name).st_ino == target:
                    try:
                        cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")[:160]
                    except OSError:
                        cmd = "?"
                    hits.append((pid, cmd))
                    break
            except OSError:
                continue
    except OSError:
        continue
print("holder pids:", hits or "NONE")

# 2) can we acquire?
f = lock_path.open("a+")
try:
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("LOCK: FREE")
    fcntl.flock(f, fcntl.LOCK_UN)
    free = True
except OSError:
    print("LOCK: HELD")
    free = False
f.close()
sys.exit(0 if free else 1)