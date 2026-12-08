# Task: harden secret redaction for nested objects and JWT shapes

In `flow_engine/secrets.py`, the current `redact_obj()` only applies `redact()` to string values.
This leaves two gaps that a real log line can hit:

1. **Dict keys are not redacted.** A log line like `{"api_key": "sk-ant-abc123456789", "Authorization": "***"}`
   keeps the key name `api_key` visible and the value is only masked by the `assigned-secret` rule
   (which `redact_shapes()` deliberately skips). `redact_obj()` must redact dict KEYS too when the key
   itself looks like a secret shape (e.g. a key named `sk-...` or containing a private-key header fragment).

2. **JWT detection is too loose.** The current JWT pattern `\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b`
   matches a bare `eyJ...` fragment with only ONE dot. A real JWT has THREE dot-separated segments
   (header.payload.signature). Tighten the pattern so that:
   - `eyJhbGciOi.test` (one dot, two segments) is NOT redacted (it is not a complete JWT)
   - `eyJhbGciOi.payload.sig` (two dots, three segments) IS redacted
   - A bare `eyJabc` (no dots) is NOT redacted
   NOTE: `tests/test_secrets_gate.py` has a planted "jwt" case built as `ey J abcdefghij . defg hijk`
   (two segments, one dot). After tightening, that planted case must be updated to a real three-segment
   JWT so the existing test suite still passes — update ONLY that one case string in that test file,
   nothing else in the tests.

Also add a new public function `redact_deep(obj)` that:
- Walks a JSON-able value (dict/list/str/other) recursively.
- Applies `redact()` to every string VALUE.
- Applies `redact()` to every string KEY of a dict.
- Returns the same shape (dict stays dict, list stays list, scalars pass through).
- Does NOT mutate the input in place (return a new structure).

Rules:
- Edit `flow_engine/secrets.py` and ONLY the one planted "jwt" case string in `tests/test_secrets_gate.py`
  (see NOTE above). Do not change any other file.
- Keep `redact()`, `redact_shapes()`, `detect_secrets()`, `scan_line()`, `has_secret()` behaviour unchanged
  for existing inputs (the rest of the existing test suite must still pass).
- Keep `SECRET_PATTERNS` and `RULE_NAMES` aligned (one name per pattern). If you add a pattern, add its name.
- The JWT tightening must not break the rest of the existing `test_secrets_gate.py` tests (the one planted
  jwt case is updated per the NOTE above; everything else stays green).