"""Tests del token de registro: formato, hash normalizado y no filtrado en repr."""

from __future__ import annotations

import hashlib
import re

from inaki.identity.domain.token import generate_token, hash_token
from inaki.shared.identity import looks_like_token


def test_format() -> None:
    for _ in range(50):
        token = generate_token()
        text = token.display()
        assert re.fullmatch(r"[A-Z2-7]{4}-[A-Z2-7]{4}", text)
        assert looks_like_token(text)
        assert token.sha256 == hash_token(text)


def test_normalized_hash() -> None:
    expected = hashlib.sha256(b"K7QM-2XPA").hexdigest()
    assert hash_token("K7QM-2XPA") == expected
    assert hash_token("k7qm2xpa") == expected
    assert hash_token("  k7qm-2xpa \n") == expected
    assert hash_token("K7QM-2XPB") != expected


def test_not_logged_in_repr() -> None:
    token = generate_token()
    text = token.display()
    flat = text.replace("-", "")
    for dump in (repr(token), str(token), f"{token}", f"{token!r}", "%s" % (token,)):
        assert text not in dump
        assert flat not in dump
