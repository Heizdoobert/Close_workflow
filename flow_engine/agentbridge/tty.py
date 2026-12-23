"""Human-terminal check and /dev/tty prompt (spec 5.2, E-23).

``human_tty`` is the ONE shared definition. It is a convenience check, not a
control: a uid-1000 process that allocates a pty and runs ``env -u CLAUDECODE``
passes it (residual R-B2W, see grants.py). Stdlib only (GAP-5).
"""

from __future__ import annotations

import os
import sys
from typing import Mapping, Optional


def human_tty(env: Optional[Mapping[str, str]] = None) -> bool:
    """True only on a foreground terminal with fds 0 and 1 on the same tty.

    A convenience check, not a control: a pty child with ``env -u CLAUDECODE``
    passes (R-B2W). ``CLAUDECODE`` present, even empty, means a model session.
    """
    if sys.platform == "win32":
        return False  # human approval is unsupported on Windows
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
    if sys.platform == "win32":
        raise OSError("unsupported on Windows: human approval needs a POSIX terminal")
    # Binary unbuffered: text "r+" on a tty raises UnsupportedOperation (not seekable).
    with open("/dev/tty", "r+b", buffering=0) as t:
        t.write(prompt.encode("utf-8", "replace"))
        return t.readline(256).decode("utf-8", "replace").rstrip("\r\n")
