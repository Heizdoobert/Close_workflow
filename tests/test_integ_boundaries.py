"""Integration tests at real boundaries: real sockets, real SQLite file, real processes, real files.

Only the boundary under test is real; nothing here mocks it. Covered elsewhere (not repeated):
redirects, plain http, FLOW_API_MAX_BYTES on a finite body and 429/500 in test_apiclient.py;
symlinks in test_claims.py. Everything writes under tmp_path; the network is 127.0.0.1 only.
"""

import contextlib
import http.server
import json
import multiprocessing
import os
import pathlib
import threading

import fake_api
import pytest

from flow_engine import apiclient, audit, claims, journal, queue_store

KEY = "sk-ant-api03-ABCDEFGHIJKLMNOP1234"  # fake key, shaped like a real one so redact() must catch it
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="symlink and fork-style semantics are POSIX")


@contextlib.contextmanager
def _local_http(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def api():
    srv = fake_api.start()
    yield srv
    srv.shutdown()
    srv.server_close()


# ---------------------------------------------------------------- 1. apiclient


def test_503_with_retry_after_is_transient_on_a_real_socket(api):
    api.fail_next = 503
    api.retry_after = "1.5"
    with pytest.raises(apiclient.ApiError) as info:
        apiclient.anthropic_call(api.base, KEY, "m", "", "ping", 64, 5)
    assert info.value.status == 503
    assert info.value.transient is True
    assert info.value.retry_after == 1.5
    assert KEY not in str(info.value)


def test_endless_body_over_max_bytes_is_refused_without_reading_it_all(monkeypatch):
    monkeypatch.setenv("FLOW_API_MAX_BYTES", "1000")
    sent = []
    done = threading.Event()

    class Endless(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("content-length", 0))
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", "1000000000")  # 1 GB promised, then streamed forever
            self.end_headers()
            chunk = b"x" * 65536
            total = 0
            try:
                while True:
                    self.wfile.write(chunk)
                    total += len(chunk)
            except OSError:  # the client hung up, as it should
                sent.append(total)
                done.set()
            self.close_connection = True

    with _local_http(Endless) as base:
        with pytest.raises(apiclient.ApiError) as info:
            apiclient.request(base + "/v1/messages", {"x-api-key": KEY}, {"a": 1}, 5)
    assert str(info.value) == "invalid argument: response over FLOW_API_MAX_BYTES"
    assert info.value.transient is False
    assert KEY not in str(info.value)
    # The client returned; wait for the handler to see the hang-up before reading `sent`.
    assert done.wait(10), "server never saw the client hang up"
    assert sent, "no bytes recorded: the check below would pass on an empty list"
    # Kernel buffers hold a few MB at most.
    assert all(n < 100_000_000 for n in sent)


# ---------------------------------------------------------------- 2. queue_store


def _queue_worker(db, tag, n, barrier, out):
    q = queue_store.SqliteQueue(db)
    popped, errors = [], []
    barrier.wait(15)  # all eight start on the same instant
    for i in range(n):
        try:
            q.call("RPUSH", "jobs", f"{tag}-{i}")
            got = q.call("LPOP", "jobs")
            if got is not None:
                popped.append(got)
        except Exception as e:  # any escape, including "database is locked", is a finding
            errors.append(f"{type(e).__name__}: {e}")
    out.put((popped, errors))


def test_eight_processes_claim_every_item_exactly_once(tmp_path):
    db = str(tmp_path / "queue.sqlite3")
    ctx = multiprocessing.get_context("spawn")
    workers, n = 8, 25
    barrier, out = ctx.Barrier(workers), ctx.Queue()
    procs = [ctx.Process(target=_queue_worker, args=(db, f"w{w}", n, barrier, out)) for w in range(workers)]
    for p in procs:
        p.start()
    results = [out.get(timeout=20) for _ in procs]
    for p in procs:
        p.join(timeout=20)
    assert all(p.exitcode == 0 for p in procs)

    claimed, errors = [], []
    for popped, errs in results:
        claimed += popped
        errors += errs
    assert errors == []

    q = queue_store.SqliteQueue(db)
    while (left := q.call("LPOP", "jobs")) is not None:  # drain whatever no worker claimed
        claimed.append(left)
    pushed = sorted(f"w{w}-{i}" for w in range(workers) for i in range(n))
    assert sorted(claimed) == pushed  # none lost, none claimed twice
    assert q.call("LLEN", "jobs") == 0


# ---------------------------------------------------------------- 3. journal


@pytest.fixture
def plans_root(tmp_path, monkeypatch):
    root = tmp_path / "plans"
    monkeypatch.setattr(journal, "_plans_dir", lambda: root)
    return root


def _journal_worker(root, pid, sid, tag, n):
    from flow_engine import journal as j

    j._plans_dir = lambda: pathlib.Path(root)  # spawn child: no plan module, so set it here
    for i in range(n):
        j.append(pid, sid, {"n": i, "worker": tag, "status": "acceptance-failed",
                            "reflection": f"try {i} with key {KEY} and text é"})


def test_four_processes_append_whole_redacted_lines(plans_root, tmp_path):
    ctx = multiprocessing.get_context("spawn")
    root, pid, sid, n = str(plans_root), "p-int", "s1", 60
    procs = [ctx.Process(target=_journal_worker, args=(root, pid, sid, f"w{w}", n)) for w in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=20)
    assert all(p.exitcode == 0 for p in procs)

    path = plans_root / pid / "journal" / f"{sid}.jsonl"
    raw = path.read_text(encoding="utf-8")
    lines = raw.split("\n")
    assert lines.pop() == ""  # the file ends with the newline of its last record
    assert all(lines), "no blank lines: each record is one whole line"
    rows = [json.loads(line) for line in lines]  # every line parses: no interleaving, no overwrite
    assert len(rows) == 4 * n
    for w in range(4):
        assert sorted(r["n"] for r in rows if r["worker"] == f"w{w}") == list(range(n))
    assert KEY not in raw and "[REDACTED]" in raw
    assert journal.read(pid, sid) == rows


def test_torn_last_line_is_dropped_by_read(plans_root):
    pid, sid = "p-torn", "s1"
    journal.append(pid, sid, {"n": 1, "status": "passed"})
    journal.append(pid, sid, {"n": 2, "status": "passed"})
    path = plans_root / pid / "journal" / f"{sid}.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"n": 3, "status": "pa')  # crash mid-write: no newline, no closing brace
    assert [r["n"] for r in journal.read(pid, sid)] == [1, 2]


def test_record_appended_after_a_torn_line_is_kept(plans_root):
    pid, sid = "p-torn2", "s1"
    journal.append(pid, sid, {"n": 1, "status": "passed"})
    path = plans_root / pid / "journal" / f"{sid}.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"n": 2, "status": "pa')  # crash mid-write
    journal.append(pid, sid, {"n": 3, "status": "passed"})  # the next run resumes and appends
    assert [r["n"] for r in journal.read(pid, sid)] == [1, 3]


# ---------------------------------------------------------------- 4. claims / audit


def _tree(tmp_path):
    root = tmp_path / "wt"
    (root / "src").mkdir(parents=True)
    (root / "src" / "mod.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    return root


def test_inside_root_resolves_a_real_file_and_refuses_bad_paths(tmp_path):
    root = _tree(tmp_path)
    assert claims.inside_root(root, "src/mod.py") == pathlib.Path(os.path.realpath(root / "src" / "mod.py"))
    assert claims.inside_root(root, "src/missing.py") is None  # nonexistent
    assert claims.inside_root(root, "../wt/README.md") is None  # ".." escape
    assert claims.inside_root(root, "src/../README.md") is None  # ".." even when it lands inside
    assert claims.inside_root(root, str(root / "README.md")) is None  # absolute
    assert claims.inside_root(root, "") is None and claims.inside_root(root, None) is None


@POSIX_ONLY
def test_inside_root_follows_a_symlink_inside_and_refuses_one_outside(tmp_path):
    root = _tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x\n", encoding="utf-8")
    try:
        os.symlink(root / "README.md", root / "inside.md")
        os.symlink(outside / "secret.txt", root / "out.txt")
        os.symlink(outside, root / "outdir")
    except OSError:
        pytest.skip("cannot create symlinks here")
    assert claims.inside_root(root, "inside.md") == pathlib.Path(os.path.realpath(root / "README.md"))
    assert claims.inside_root(root, "out.txt") is None
    assert claims.inside_root(root, "outdir/secret.txt") is None  # escape through a linked directory


def test_file_line_citation_past_eof_is_flagged(tmp_path):
    root = _tree(tmp_path)  # src/mod.py has 3 lines
    ok = audit.claims(str(root), [("docs/r.md", 1, "see src/mod.py:3 for the constant")])
    past = audit.claims(str(root), [("docs/r.md", 2, "see src/mod.py:4 for the constant")])
    assert ok == []
    assert len(past) == 1 and "has 3 lines" in past[0]


@pytest.mark.parametrize("ch", [" ", " ", "\u0085", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"])
def test_record_with_unicode_line_separator_in_a_string_is_read_back_whole(plans_root, ch):
    # str.splitlines() splits on these too; json.dumps(ensure_ascii=False) can emit U+2028/2029/0085 raw.
    pid, sid = "p-sep", "s1"
    entries = [{"n": i, "reflection": f"before{ch}after {i}"} for i in range(3)]
    for e in entries:
        journal.append(pid, sid, e)
    assert journal.read(pid, sid) == entries
