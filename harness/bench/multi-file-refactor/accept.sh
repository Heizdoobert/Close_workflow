#!/bin/sh
set -e
python3 - <<'PY'
import inspect
from flow_engine import journal, textcut

assert hasattr(textcut, "cut_utf8"), "flow_engine/textcut.py with cut_utf8 is missing"

cut = textcut.cut_utf8
assert cut("", 5) == ""
assert cut("abc", 0) == ""
assert cut("abc", 99) == "abc"
s = "Tiếng Việt"
for limit in range(0, len(s.encode("utf-8")) + 1):
    out = cut(s, limit)
    assert isinstance(out, str), f"limit {limit} returned {type(out)}"
    assert len(out.encode("utf-8")) <= limit, f"limit {limit} returned more bytes"
    assert s.startswith(out), f"limit {limit} returned a prefix that is not a prefix"
assert cut(s, 4).encode("utf-8") <= s.encode("utf-8")[:4], "a cut crossed a character boundary"

src = inspect.getsource(journal)
assert "cut_utf8" in src, "journal.py still inlines the cut instead of using textcut.cut_utf8"
assert "errors=\"ignore\"" not in src, "journal.py still decodes a sliced buffer"
PY
python3 -m pytest -q tests/test_reflection_journal.py -x
