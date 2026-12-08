#!/bin/bash
# reward: redact_obj redacts dict keys; JWT pattern requires two dots; redact_deep exists and works
set -euo pipefail
repo="$PWD"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"
PYTHONPATH="$repo" python3 - <<'PY'
from flow_engine import secrets

# --- 1. redact_obj must redact dict keys that look like secrets ---
obj = {"api_key": "sk-ant-Q1w2E3r4T5y6U7i8O9p0", "safe": "value"}
out = secrets.redact_obj(obj)
assert isinstance(out, dict)
# the VALUE must be masked (assigned-secret rule handles sk- shape via SECRET_PATTERNS)
assert "[REDACTED]" in str(out.get("api_key", "")), out
# a key that IS a secret shape (e.g. a private-key fragment) must be masked in the key too
obj2 = {"-----BEGIN PRIVATE KEY-----fragment": "x"}
out2 = secrets.redact_obj(obj2)
assert any("[REDACTED]" in k for k in out2), out2

# --- 2. JWT pattern tightened: needs two dots ---
assert secrets.has_secret("eyJhbGciOi.payload.sig") is True, "real JWT (2 dots) must be detected"
assert secrets.has_secret("eyJhbGciOi.test") is False, "one-dot fragment is not a JWT"
assert secrets.has_secret("eyJabc") is False, "bare eyJ fragment is not a JWT"
# redact() masks the JWT shape
masked = secrets.redact("token=eyJhbGciOi.payload.sig end")
assert "eyJhbGciOi" not in masked, masked

# --- 3. redact_deep exists and walks nested structures ---
assert callable(getattr(secrets, "redact_deep", None)), "redact_deep must exist"
nested = {"outer": [{"inner": "sk-ant-Q1w2E3r4T5y6U7i8O9p0"}, "plain"], "n": 5}
deep = secrets.redact_deep(nested)
assert isinstance(deep, dict)
assert isinstance(deep["outer"], list)
assert "[REDACTED]" in str(deep["outer"][0]["inner"]), deep
assert deep["outer"][1] == "plain"
assert deep["n"] == 5
# must not mutate the input
assert nested["outer"][0]["inner"] == "sk-ant-Q1w2E3r4T5y6U7i8O9p0", "redact_deep must not mutate input"

# --- 4. existing behaviour unchanged ---
assert secrets.redact("sk-" + "a" * 20) == "[REDACTED]"
assert secrets.redact("xox" + "b-" + "1234567890abcdefghij") == "[REDACTED]"
assert secrets.detect_secrets("nothing secret here") == []
assert secrets.redact_shapes("token = self.next_token()") == "token = self.next_token()"

print("secret-redact-hardening: all assertions passed")
PY