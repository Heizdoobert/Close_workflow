"""Human-terminal check and /dev/tty prompt (spec 5.2, E-23).

``human_tty`` is the ONE shared definition. It is a convenience check, not a
control: a uid-1000 process that allocates a pty and runs ``env -u CLAUDECODE``
passes it (residual R-B2W, see grants.py). Stdlib only (GAP-5).
"""

from __future__ import annotations

import os
from typing import Mapping, Optional


def human_tty(env: Optional[Mapping[str, str]] = None) -> bool:
    """True only on a foreground terminal with fds 0 and 1 on the same tty.

    A convenience check, not a control: a pty child with ``env -u CLAUDECODE``
    passes (R-B2W). ``CLAUDECODE`` present, even empty, means a model session.
    """
    if "CLAUDECODE" in (os.environ if env is None else env):
        return False
    try:
        return (
            os.isatty(0)
            and os.isatty(1)
            and os.ttyname(0) == os.ttyname(1)
            and os.tcgetpgrp(0) == os.getpgrp()
        )
    except OSError:
        return False


def _read_tty(prompt: str) -> str:
    """Prompt on and read one line (max 256 chars) from /dev/tty, never stdin."""
    with open("/dev/tty", "r+", encoding="utf-8", errors="replace") as t:
        t.write(prompt)
        t.flush()
        return t.readline(256).rstrip("\n")
