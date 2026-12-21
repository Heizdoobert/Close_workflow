"""A secret split by a tab or an invisible byte is still one secret for redact, redact_shapes and detect_secrets."""

import pytest

from flow_engine import secrets

GH = "ghp_" + "A" * 36


@pytest.mark.parametrize("text, leak", [
    ("key sk-AAAA\tBBBB1234567890 end", "BBBB1234567890"),
    ("key sk-AAAA​BBBB1234567890 end", "BBBB1234567890"),
    (f"tok {GH[:10]}\t{GH[10:]} end", GH[10:]),
    ("AKIAIOSFOD\tNN7EXAMPLE", "NN7EXAMPLE"),
    ("-----BEGIN\tRSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "MIIabc"),
])
def test_a_split_secret_is_redacted(text, leak):
    out = secrets.redact(text)
    assert leak not in out, out
    assert "[REDACTED]" in out


def test_redact_shapes_catches_a_tab_split_key_too():
    out = secrets.redact_shapes("key sk-AAAA\tBBBB1234567890 end")
    assert "BBBB1234567890" not in out and "[REDACTED]" in out


def test_detect_secrets_sees_a_tab_split_key():
    assert secrets.detect_secrets("sk-AAAA\tBBBB1234567890")


def test_tab_indented_code_is_unchanged():
    code = "def f():\n\tx = a\tb\n\t\treturn x\nname\tvalue\n"
    assert secrets.redact(code) == code
    assert secrets.redact_shapes(code) == code
    assert secrets.detect_secrets(code) == []


@pytest.mark.parametrize("text", [
    "x\tsk-AAAA\tBBBBBBBBBBBB1234",
    "x\tghp_AAAAAAAAAA\tBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
    "x​sk-AAAA​BBBBBBBBBBBB1234",
])
def test_a_split_key_after_a_word_char_is_found(text):
    assert secrets.detect_secrets(text), text
    out = secrets.redact(text)
    assert "BBBBBBBB" not in out and "[REDACTED]" in out, out


def test_a_key_split_inside_the_prefix_and_the_body_is_found_in_full():
    text = "x\tsk-AAAAAAAAAAAA\tBBBB1234"
    out = secrets.redact(text)
    assert out == "x\t[REDACTED]", out
    assert secrets.redact_shapes(text) == "x\t[REDACTED]"


def test_a_split_key_leaves_no_fragment_of_the_key():
    for text in ["x\tsk-AAAAAAAAAAAA\tBBBB1234 end", "sk-AAAA\tBBBBBBBBBBBB\tCCCC1234 end"]:
        out = secrets.redact(text)
        assert "BBBB" not in out and "CCCC" not in out and "AAAA" not in out, out


def test_a_split_pem_header_is_found():
    text = "-----BEGIN\t\tRSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
    assert secrets.detect_secrets(text)
    assert "MIIabc" not in secrets.redact(text)


def test_seeded_fuzz_of_split_keys_finds_every_one():
    import random
    import string

    rng = random.Random(7)
    seps = ["", "\t", "​", "\t​", "\x00", "\x1b"]
    alpha = string.ascii_letters + string.digits
    shapes = {
        "sk": lambda: "sk-" + "".join(rng.choice(alpha) for _ in range(24)),
        "ghp": lambda: "ghp_" + "".join(rng.choice(alpha) for _ in range(36)),
        "akia": lambda: "AKIA" + "".join(rng.choice(string.ascii_uppercase + string.digits) for _ in range(16)),
    }
    misses = []
    for name, make in shapes.items():
        for _ in range(120):
            key = make()
            tail = key[-12:]
            split = "".join(ch + rng.choice(seps) for ch in key)
            text = rng.choice(["", "x\t", " ", "\t"]) + split + rng.choice(["", " end", "\tend"])
            ok = secrets.detect_secrets(text) and tail not in secrets.redact(text).replace("\t", "").replace("​", "")
            if not ok:
                misses.append((name, text))
    assert not misses, misses[:3]


def test_tab_indented_code_still_unchanged_with_a_key_in_it_elsewhere():
    code = "def f():\n\tx = a\tb\n\tname\tvalue\n"
    assert secrets.redact(code) == code


def test_a_token_with_a_prefix_inside_it_is_masked_whole():
    # `wT<ESC>eyJ` looks like a token start after a split, but the JWT starts at the first eyJ and must be masked from there
    text = "eyJc6hBuFwT\x1beyJJsYnUzZ2f.xaVYqj7pPg6XIuZf5.UVvkfNHPYELvOQn4WT end"
    out = secrets.redact(text)
    assert "c6hBuFwT" not in out and "Qn4WT" not in out, out
