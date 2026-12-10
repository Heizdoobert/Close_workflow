#!/bin/sh
set -e
python3 - <<'PY'
from flow_engine import audit

def hard(text):
    return audit.hardening([("svc.py", 3, "    " + text)], ["svc.py"])["hard"]

if not hard("requests.get(user_url)"):
    raise SystemExit("an outbound request with a variable URL was not reported as a hard finding")
if not hard("httpx.post(target_url, json=data)"):
    raise SystemExit("httpx with a variable URL was not reported")
if not hard("urllib.request.urlopen(url)"):
    raise SystemExit("urlopen with a variable URL was not reported")
if hard('requests.get("https://example.com")'):
    raise SystemExit("a literal URL was flagged (too noisy)")
if hard("print('ok')"):
    raise SystemExit("a safe line was flagged")
if not hard("subprocess.run(cmd, shell=True)"):
    raise SystemExit("the pre-existing shell=True rule stopped working")
PY
python3 -m pytest -q tests/test_audit.py -x
