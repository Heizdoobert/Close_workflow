"""Exclusive OS file lock, stdlib only (msvcrt on Windows, fcntl elsewhere). Leaf module: imports nothing from flow_engine.

The lock is held by the open file object: the OS releases it when the process dies.
"""

import os
import time


def acquire(f, blocking=True):
    """Lock the file object f. Non-blocking raises OSError while another holder has it; blocking waits.

    ponytail: blocking waits with no timeout; a live holder only does one short write, a dead one releases the lock.
    """
    if os.name == "nt":
        import msvcrt

        f.seek(0)  # msvcrt locks the byte at the current position: always byte 0
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not blocking:
                    raise
                time.sleep(0.01)  # LK_LOCK gives up after ~10 s; poll instead
    import fcntl

    fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))


def release(f):
    if os.name == "nt":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f, fcntl.LOCK_UN)
