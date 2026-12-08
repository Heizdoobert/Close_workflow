# Task: TTL-aware queue operations in SqliteQueue

Add three new Redis-compatible commands to `flow_engine/queue_store.py` (class `SqliteQueue`):

1. **`_cmd_SETNX(key, value)`** — set the key only if it does not already exist (and is not expired).
   Return `"OK"` when the key was set, `None` (Python) when the key already existed.
   Must respect the same TTL/companion-row mechanics as `_cmd_SET` (a SETNX with EX must store the expiry;
   an existing live key must NOT be overwritten).

2. **`_cmd_HSETNX(key, field, value)`** — set a hash field only if the field does not already exist.
   Return `1` when the field was set, `0` when it already existed.
   Must respect hash TTL: an expired hash key reads as empty (same as `_cmd_HGETALL` after expiry).

3. **`_cmd_LLEN(key)`** — return the length of a list stored under `key`, or `0` when the key does not exist
   or is expired. (You will also need `_cmd_LPUSH`/`_cmd_RPUSH`/`_cmd_LPOP`/`_cmd_LRANGE` to make LLEN testable,
   but keep them minimal: LPUSH/RPUSH append, LPOP removes from the left, LRANGE returns the full list left-to-right.)

Rules:
- Only edit `flow_engine/queue_store.py`. Do not change any other file.
- Follow the existing style: `_tx` context manager for every write, `_prune` before reads/writes,
  `_TTL_PREFIX` companion rows for hash TTL, `QueueError` for bad input.
- Expiry semantics must match Redis: an expired key reads as nonexistent for ALL commands above.
- The `call()` dispatcher already routes `_cmd_<NAME>` automatically; no change needed there.
- Keep the diff small and focused. No new imports unless strictly required.