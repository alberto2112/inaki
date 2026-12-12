"""Tests de los tipos compartidos de identidad."""

from __future__ import annotations

import pytest

from inaki.shared.identity import (
    USER_CHANNEL,
    IdentityScope,
    normalize_token,
    looks_like_token,
)


@pytest.mark.parametrize("text", ["K7QM-2XPA", "k7qm-2xpa", "K7QM2XPA", " k7qm-2xpa "])
def test_looks_like_token_accepts_forms_valid(text: str) -> None:
    assert looks_like_token(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "hola",
        "K7QM-2XP",
        "K7QM-2XPAA",
        "K7QM-2XP1",
        "K7QM 2XPA",
        "hola K7QM-2XPA",
        "K7QM--2XPA",
    ],
)
def test_looks_like_token_rejects_noise(text: str) -> None:
    assert looks_like_token(text) is False


def test_normalize_token_canonical() -> None:
    assert normalize_token(" k7qm-2xpa ") == "K7QM-2XPA"
    assert normalize_token("k7qm2xpa") == "K7QM-2XPA"


def test_identity_scope_is_namedtuple_hashable() -> None:
    a = IdentityScope("user", "alberto")
    assert a == ("user", "alberto")
    assert a.channel == "user"
    assert a.chat_id == "alberto"
    assert {a: 1}[IdentityScope("user", "alberto")] == 1
    channel, chat = a
    assert (channel, chat) == ("user", "alberto")


def test_channel_user_is_user() -> None:
    assert USER_CHANNEL == "user"
