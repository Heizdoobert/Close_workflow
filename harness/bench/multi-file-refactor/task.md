# multi-file-refactor: extract the byte-safe cut into its own module

`flow_engine/journal.py` cuts a single over-long line on a UTF-8 character boundary inside
`brief()`:

    kept = [lines[-1].encode("utf-8")[:limit].decode("utf-8", errors="ignore")]

That rule is needed by more than one caller, and inlining it again is how the "half a character"
bug comes back. Extract it, do not duplicate it.

Do this:
1. Create `flow_engine/textcut.py` with `cut_utf8(text, limit) -> str`: the longest prefix of
   `text` whose UTF-8 encoding is at most `limit` bytes, never a broken character, never longer
   than `text`.
2. `flow_engine/journal.py` must import and use `cut_utf8` instead of the inline expression.
   `brief()` keeps its current behaviour and signature.
3. `cut_utf8` must handle limit 0, a limit larger than the text, and non-ASCII text.

The acceptance imports both modules, checks the boundary behaviour and that `journal` really
delegates to the shared helper.
