"""``GET /v1/sessions/{id}/messages?around=|after=``: pages anchored on one message.

``around`` holds the message with up to ``limit // 2`` older and the rest newer neighbours,
``after`` is the ``limit`` messages right after it. Every page is newest first and carries
``siguiente`` (older cursor or ``null``) and ``recientes`` (the id to pass as ``after`` for the
next newer page, ``null`` when the page reaches the newest message and without around/after).
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Message, MessageOrigin, Role
from tests.channels.gateway.conftest import link
from tests.channels.gateway.test_sessions_api import _create
from tests.conftest import FakeIdentityGate


@pytest.fixture
def h_marta(store, fake_identity_gate: FakeIdentityGate, marta) -> dict[str, str]:
    return link(store, fake_identity_gate, marta, "dev-m", "tok-marta")


def _seed(history: SQLiteHistoryStore, sid: str, n: int, agent: str = "dev") -> list[int]:
    """``n`` rows m0..m{n-1}; returns their row ids oldest first."""

    async def _go() -> list[int]:
        return [
            int(
                await history.append(  # type: ignore[arg-type]
                    agent, Message(role=Role.USER, content=f"m{i}"), "gateway", sid
                )
            )
            for i in range(n)
        ]

    return asyncio.run(_go())


def _get(client: TestClient, headers: dict[str, str], sid: str, query: str = "") -> dict:
    r = client.get(f"/v1/sessions/{sid}/messages{query}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _contents(body: dict) -> list[str]:
    return [m["content"] for m in body["mensajes"]]


@pytest.fixture
def session(client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore):
    """A session with 20 messages m0..m19 and their ids."""
    sid = _create(client, h_marta)["session_id"]
    ids = _seed(history, sid, 20)
    return sid, ids


# --- recientes without around/after (and before keeps its behaviour) -----------------


def test_plain_and_before_pages_carry_recientes_null_and_keep_their_cursor(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    first = _get(client, h_marta, sid, "?limit=5")
    second = _get(client, h_marta, sid, f"?limit=5&before={first['siguiente']}")

    assert set(first) == {"mensajes", "siguiente", "recientes"}
    assert first["recientes"] is None and second["recientes"] is None
    assert _contents(first) == ["m19", "m18", "m17", "m16", "m15"]
    assert first["siguiente"] == ids[15]
    assert _contents(second) == ["m14", "m13", "m12", "m11", "m10"]


# --- around ---------------------------------------------------------------------------


def test_around_returns_half_older_the_rest_newer_newest_first(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?around={ids[10]}&limit=6")

    # target m10 + 3 older (m7..m9) + 2 newer (m11, m12)
    assert _contents(body) == ["m12", "m11", "m10", "m9", "m8", "m7"]
    assert body["siguiente"] == ids[7]  # older pages exist: pass it as ``before``
    assert body["recientes"] == ids[12]  # newer pages exist: pass it as ``after``


def test_around_cursors_continue_in_both_directions_without_gaps(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session
    body = _get(client, h_marta, sid, f"?around={ids[10]}&limit=6")

    older = _get(client, h_marta, sid, f"?limit=4&before={body['siguiente']}")
    newer = _get(client, h_marta, sid, f"?limit=4&after={body['recientes']}")

    assert _contents(older) == ["m6", "m5", "m4", "m3"]
    assert _contents(newer) == ["m16", "m15", "m14", "m13"]
    assert newer["recientes"] == ids[16] and newer["siguiente"] == ids[13]


def test_around_the_oldest_message_has_no_older_cursor_and_takes_newer_to_fill(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?around={ids[0]}&limit=6")

    assert _contents(body) == ["m5", "m4", "m3", "m2", "m1", "m0"]
    assert body["siguiente"] is None
    assert body["recientes"] == ids[5]


def test_around_the_newest_message_reaches_the_end(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?around={ids[19]}&limit=6")

    assert _contents(body) == ["m19", "m18", "m17", "m16"]
    assert body["recientes"] is None
    assert body["siguiente"] == ids[16]


def test_around_in_a_short_session_has_neither_cursor(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]
    ids = _seed(history, sid, 3)

    body = _get(client, h_marta, sid, f"?around={ids[1]}")

    assert _contents(body) == ["m2", "m1", "m0"]
    assert body["siguiente"] is None and body["recientes"] is None


def test_around_with_limit_one_is_just_that_message_with_both_cursors(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?around={ids[10]}&limit=1")

    assert _contents(body) == ["m10"]
    assert body["siguiente"] == ids[10] and body["recientes"] == ids[10]


def test_around_exact_fit_has_no_phantom_cursors(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]
    ids = _seed(history, sid, 5)

    body = _get(client, h_marta, sid, f"?around={ids[2]}&limit=5")

    assert _contents(body) == ["m4", "m3", "m2", "m1", "m0"]
    assert body["siguiente"] is None and body["recientes"] is None


def test_around_unknown_id_is_404_mensaje_no_encontrado(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    r = client.get(f"/v1/sessions/{sid}/messages?around=999999", headers=h_marta)

    assert r.status_code == 404
    assert r.json()["error"] == "mensaje_no_encontrado"


def test_around_id_of_another_session_is_404(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore, session
) -> None:
    sid, _ = session
    other = _create(client, h_marta)["session_id"]
    foreign = _seed(history, other, 2)[0]

    r = client.get(f"/v1/sessions/{sid}/messages?around={foreign}", headers=h_marta)

    assert r.status_code == 404 and r.json()["error"] == "mensaje_no_encontrado"


def test_around_session_of_another_user_stays_a_session_404(
    client: TestClient, h_marta: dict[str, str], session, store, fake_identity_gate
) -> None:
    from inaki.kernel.domain.identity import ResolvedUser, UserRole

    sid, ids = session
    luis = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
    h_luis = link(store, fake_identity_gate, luis, "dev-l", "tok-luis")

    r = client.get(f"/v1/sessions/{sid}/messages?around={ids[3]}", headers=h_luis)

    assert r.status_code == 404 and r.json()["error"] == "sesion_no_encontrada"


# --- after ----------------------------------------------------------------------------


def test_after_returns_the_limit_messages_right_after_newest_first(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?after={ids[5]}&limit=3")

    assert _contents(body) == ["m8", "m7", "m6"]
    assert body["recientes"] == ids[8]
    assert body["siguiente"] == ids[6]  # the anchor and everything before it are older


def test_after_chain_reaches_the_newest_message_and_stops(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session
    seen: list[str] = []
    cursor = ids[15]

    for _ in range(5):
        body = _get(client, h_marta, sid, f"?after={cursor}&limit=2")
        seen += reversed(_contents(body))  # oldest to newest
        if body["recientes"] is None:
            break
        cursor = body["recientes"]

    assert seen == ["m16", "m17", "m18", "m19"]
    assert body["recientes"] is None


def test_after_exact_fit_has_no_phantom_recientes(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?after={ids[16]}&limit=3")

    assert _contents(body) == ["m19", "m18", "m17"]
    assert body["recientes"] is None


def test_after_the_newest_message_is_an_empty_page(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    body = _get(client, h_marta, sid, f"?after={ids[19]}")

    assert body == {"mensajes": [], "siguiente": None, "recientes": None}


def test_after_limit_is_capped_at_100_like_before(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]
    ids = _seed(history, sid, 130)

    body = _get(client, h_marta, sid, f"?after={ids[0]}&limit=5000")

    assert len(body["mensajes"]) == 100 and body["recientes"] == ids[100]


# --- validation -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "?around=1&after=2",
        "?around=1&before=2",
        "?after=1&before=2",
        "?around=1&after=2&before=3",
        "?around=0",
        "?after=0",
        "?around=abc",
        "?after=-1",
    ],
)
def test_invalid_or_combined_parameters_are_422(
    client: TestClient, h_marta: dict[str, str], session, query: str
) -> None:
    sid, _ = session

    r = client.get(f"/v1/sessions/{sid}/messages{query}", headers=h_marta)

    assert r.status_code == 422, r.text
    assert r.json()["error"] == "solicitud_invalida"


def test_around_and_after_accept_the_limit_validation_of_before(
    client: TestClient, h_marta: dict[str, str], session
) -> None:
    sid, ids = session

    assert (
        client.get(f"/v1/sessions/{sid}/messages?around={ids[1]}&limit=0", headers=h_marta)
    ).status_code == 422


# --- the existing filtering and attachment logic still hold on the new pages ----------


def test_messages_the_person_did_not_write_stay_hidden_on_around_and_after_pages(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]

    async def seed() -> list[int]:
        out = []
        for content, origin in [
            ("a", None),
            ("daily routine", MessageOrigin.SCHEDULER),
            ("b", None),
            ("[bg-1] listo", MessageOrigin.BACKGROUND),
            ("c", None),
        ]:
            out.append(
                await history.append(
                    "dev",
                    Message(role=Role.USER, content=content, origin=origin),
                    "gateway",
                    sid,
                )
            )
        return [int(i) for i in out if i is not None]

    ids = asyncio.run(seed())

    around = _get(client, h_marta, sid, f"?around={ids[2]}&limit=5")
    after = _get(client, h_marta, sid, f"?after={ids[0]}&limit=4")

    assert _contents(around) == ["c", "b", "a"]
    assert _contents(after) == ["c", "b"]
    # an ``around`` anchored on a hidden row is still a valid anchor
    assert _contents(_get(client, h_marta, sid, f"?around={ids[1]}&limit=3")) == ["b", "a"]


def test_attachments_are_associated_on_around_and_after_pages(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore, session
) -> None:
    from datetime import datetime, timezone

    from inaki.channels.gateway.files import File

    sid, ids = session
    files = client.app.state.files  # type: ignore[attr-defined]

    async def register() -> None:
        await files.register(
            File(
                file_id="f-assoc",
                user_id="marta",
                session_id=sid,
                agent_id="dev",
                path="/ws/a.png",
                name="a.png",
                mime="image/png",
                sha256="x",
                size=3,
                created=datetime(2026, 1, 1, tzinfo=timezone.utc),
                message_id=ids[10],
                origin="usuario",
            )
        )

    asyncio.run(register())

    around = _get(client, h_marta, sid, f"?around={ids[10]}&limit=4")
    after = _get(client, h_marta, sid, f"?after={ids[8]}&limit=4")

    for body in (around, after):
        holder = next(m for m in body["mensajes"] if m["id"] == ids[10])
        assert [a["file_id"] for a in holder["adjuntos"]] == ["f-assoc"]
        assert holder["adjuntos"][0]["origen"] == "usuario"
        others = [m for m in body["mensajes"] if m["id"] != ids[10]]
        assert all(not m.get("adjuntos") for m in others)
