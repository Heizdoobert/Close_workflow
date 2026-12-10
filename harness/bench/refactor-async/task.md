# refactor-async: a short RESP read must not be trusted

`flow_engine/resp.py` reads a bulk reply with `f.read(n + 2)[:-2]`. When the peer closes the
connection early (or a proxy truncates the stream) this silently returns a shorter value, so a
caller sees a half-written value as a real one. That is the async/IO bug class this task covers.

Do this:
1. In `flow_engine/resp.py`, make the bulk-string branch of `_read` check how many bytes came back.
   A read shorter than `n + 2`, or one that does not end with `\r\n`, must raise `RedisError`
   (the module's own exception) instead of returning a truncated value.
2. Keep the happy path identical: a well-formed `$N\r\n...\r\n` reply still returns the string,
   `$-1` still returns None, arrays and the other reply kinds are untouched.
3. Do not add a dependency and do not change the public API.

The acceptance feeds `_read` a stream that returns fewer bytes than the declared length and
requires `RedisError`.
