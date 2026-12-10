#!/bin/sh
set -e
python3 - <<'PY'
from flow_engine import resp

class Short:
    def __init__(self, lines, chunk=b"ab"):
        self.lines, self.chunk = list(lines), chunk
    def readline(self):
        return self.lines.pop(0) if self.lines else b""
    def read(self, n):
        return self.chunk

# declared 10 bytes, the stream hands back 2 and no CRLF -> must not be accepted as a value
try:
    resp.Redis()._read(Short([b"$10\r\n"]))
except resp.RedisError:
    pass
else:
    raise SystemExit("truncated bulk reply was returned as a value")

# happy path still works
class Whole:
    def __init__(self, data): self.data = data
    def readline(self): return b"$3\r\n"
    def read(self, n): return self.data[:n]
assert resp.Redis()._read(Whole(b"abc\r\n")) == "abc"

# nil bulk still None
class Nil:
    def readline(self): return b"$-1\r\n"
    def read(self, n): raise AssertionError("must not read a nil bulk")
assert resp.Redis()._read(Nil()) is None
PY
python3 -m pytest -q tests/test_engine.py tests/test_recover.py -x
