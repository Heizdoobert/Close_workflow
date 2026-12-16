"""Human approval grant: only a confirmed human action may approve or retry a plan."""

import contextlib
import contextvars


class HumanRequired(ValueError):
    pass


_G = contextvars.ContextVar("flow_human_grant", default=False)


@contextlib.contextmanager
def grant():
    tok = _G.set(True)
    try:
        yield
    finally:
        _G.reset(tok)


def granted():
    return _G.get()


def require(action):
    if not granted():
        raise HumanRequired(
            f"flow-task {action} is refused: a human has not confirmed this run "
            "(confirm with --confirm or answer y at the prompt)"
        )
