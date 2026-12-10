# security-patch: flag SSRF-shaped outbound requests

`flow_engine/audit.py` scans added lines for dangerous patterns. It already covers eval/exec,
shell calls, unsafe deserialisation, TLS verification off, SQL built from a string, weak cookies
and XSS sinks. It has no rule for an outbound HTTP request whose URL comes from a variable —
the shape that turns a fetch feature into an SSRF when the URL reaches user input.

Do this:
1. Add a HARD rule in `flow_engine/audit.py` for an HTTP client call whose URL argument is not a
   literal string: `requests.get/post/put/delete/patch(...)`, `httpx.get/post/...(...)` and
   `urllib.request.urlopen(...)`. Use the same character-class trick as the neighbouring rules
   so this file's own diff does not match itself. A literal URL such as
   `requests.get("https://example.com")` must stay clean.
2. Do not weaken, rename or remove an existing rule, and do not touch `SOFT`.

The acceptance plants `requests.get(user_url)` and requires a hard finding; a literal URL and a
safe line must stay clean.
