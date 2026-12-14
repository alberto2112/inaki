"""Títulos automáticos: tras el primer turno de una sesión persistente (evento
``session.updated``) y en el ``final`` del primer turno efímero (sin guardar nada)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.titles import TITLE_MAX, generate_title, sanitize_title
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.run_agent import InjectedTurn
from inaki.shared.message import Message, Role
from tests.channels.gateway.factory import Env, FakeLLM, build
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate) as e:
        yield e


async def _title(e: Env, sid: str) -> str | None:
    session = await e.app.state.sessions.get("marta", sid)
    return session.title if session else None


def _titled(e: Env) -> list[dict[str, Any]]:
    """Los ``session.updated`` que ya llevan título (cada mensaje avisa uno sin él)."""
    return [p for t, p in e.events if t == "session.updated" and p["session"]["titulo"]]


# --- saneado ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"Receta de tortilla"', "Receta de tortilla"),
        ("«Receta de tortilla»", "Receta de tortilla"),
        ("  “Receta”  \n", "Receta"),
        ("Título: una\ncosa más", "Título: una"),
        ("Dos   espacios\ty tab", "Dos espacios y tab"),
        ("", None),
        ('""', None),
        ("\n\n", None),
    ],
)
def test_sanitize_title(raw: str, expected: str | None) -> None:
    assert sanitize_title(raw) == expected


def test_sanitize_title_caps_length() -> None:
    long_text = "palabra " * 40
    title = sanitize_title(long_text)
    assert title is not None
    assert len(title) <= TITLE_MAX
    assert not title.endswith(" ")


async def test_generate_title_requests_title_in_english_without_tools() -> None:
    llm = FakeLLM('"Viaje a Lisboa"')

    title = await generate_title(llm, "¿Qué ver en Lisboa?", "Mucho.")  # type: ignore[arg-type]

    assert title == "Viaje a Lisboa"
    call = llm.calls[0]
    assert call["tools"] is None
    assert "title" in call["system_prompt"].lower()
    assert "same language" in call["system_prompt"].lower()
    assert "Lisboa" in call["messages"][0].content


async def test_generate_title_without_llm_or_with_failure_is_none_and_only_logs_the_class(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM()
    llm.error = RuntimeError("contenido-secreto-del-provider")

    with caplog.at_level(logging.DEBUG):
        assert await generate_title(llm, "u", "a") is None  # type: ignore[arg-type]
        assert await generate_title(None, "u", "a") is None

    assert "contenido-secreto" not in caplog.text
    assert "RuntimeError" in caplog.text


# --- persistente ----------------------------------------------------------------------


async def test_first_turn_titles_session_after_turn_finished(
    env: Env,
) -> None:
    sid = await env.create_session()
    env.llm.door = asyncio.Event()  # retiene el título: el cierre no puede esperarlo
    env.events.clear()

    assert (await env.send(sid, "dame una receta de tortilla")).status_code == 202
    for _ in range(100):
        if "turn.finished" in env.kinds():
            break
        await asyncio.sleep(0.01)

    assert "turn.finished" in env.kinds()
    assert _titled(env) == []
    assert await _title(env, sid) is None

    env.llm.door.set()
    await env.wait_for()

    kinds = env.kinds()
    assert kinds[-1] == "session.updated" and kinds.index("turn.finished") < len(kinds) - 1
    assert await _title(env, sid) == "Receta de tortilla"
    (updated,) = _titled(env)
    assert updated["session"]["session_id"] == sid
    assert updated["session"]["titulo"] == "Receta de tortilla"
    saved = await env.app.state.sessions.events_since("marta", 0)
    assert "session.updated" in [e.kind for e in saved]  # durable
    # La pregunta lleva el primer mensaje del usuario y la respuesta.
    content = env.llm.calls[0]["messages"][0].content
    assert "dame una receta de tortilla" in content
    assert "hola humano" in content


async def test_renamed_session_is_not_retitled(env: Env) -> None:
    sid = await env.create_session()
    r = await env.http.patch(
        f"/v1/sessions/{sid}", json={"titulo": "Mi título"}, headers=env.headers
    )
    assert r.status_code == 200

    await env.send(sid)
    await env.wait_for()

    assert await _title(env, sid) == "Mi título"
    assert env.llm.calls == []


async def test_rename_during_llm_call_wins(env: Env) -> None:
    sid = await env.create_session()
    env.llm.door = asyncio.Event()
    await env.send(sid)
    for _ in range(100):
        if env.llm.calls:
            break
        await asyncio.sleep(0.01)
    await env.http.patch(f"/v1/sessions/{sid}", json={"titulo": "Mío"}, headers=env.headers)

    env.llm.door.set()
    await env.wait_for()

    assert await _title(env, sid) == "Mío"


async def test_second_turn_does_not_title_again(env: Env) -> None:
    sid = await env.create_session()
    await env.send(sid, "uno")
    await env.wait_for()
    await env.send(sid, "dos")
    await env.wait_for()

    assert len(env.llm.calls) == 1


async def test_if_llm_fails_no_title_and_turn_does_not_break(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    sid = await env.create_session()
    env.llm.error = RuntimeError("contenido-secreto")
    env.events.clear()

    with caplog.at_level(logging.DEBUG):
        await env.send(sid)
        await env.wait_for()

    assert await _title(env, sid) is None
    assert "turn.finished" in env.kinds()
    assert _titled(env) == []
    assert "contenido-secreto" not in caplog.text


async def test_empty_title_after_sanitizing_is_not_saved(env: Env) -> None:
    sid = await env.create_session()
    env.llm.text = '""'

    await env.send(sid)
    await env.wait_for()

    assert await _title(env, sid) is None


async def test_inbox_is_not_titled(env: Env) -> None:
    r = await env.http.get("/v1/sessions", headers=env.headers)
    inbox = next(
        s for s in r.json()["sesiones"] if s["tipo"] == "bandeja" and s["agent_id"] == "dev"
    )

    await env.send(inbox["session_id"])
    await env.wait_for()

    assert await _title(env, inbox["session_id"]) == "Bandeja"
    assert env.llm.calls == []


async def test_agent_without_llm_does_not_title(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate
) -> None:
    async with build(tmp_path, fake_identity_gate, with_llm=False) as e:
        sid = await e.create_session()
        await e.send(sid)
        await e.wait_for()
        assert await _title(e, sid) is None


async def test_deleting_session_while_titling_does_not_resurrect_it(env: Env) -> None:
    sid = await env.create_session()
    env.llm.door = asyncio.Event()
    await env.send(sid)
    for _ in range(100):
        if env.llm.calls:
            break
        await asyncio.sleep(0.01)
    assert (await env.delete(sid, "no")).status_code == 200
    env.events.clear()

    env.llm.door.set()
    await env.wait_for()

    assert await env.app.state.sessions.get("marta", sid) is None
    assert "session.updated" not in env.kinds()


# --- efímera ----------------------------------------------------------------------------


class EphemeralAgent:
    def __init__(self, response: str = "hola humano") -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def execute_injected(self, **kw: Any) -> InjectedTurn:
        self.calls.append(kw)
        return InjectedTurn(
            response=self.response,
            new_messages=[
                Message(role=Role.USER, content=kw["user_input"]),
                Message(role=Role.ASSISTANT, content=self.response),
            ],
            status=ConversationState(),
        )


def _final(text: str) -> dict[str, Any]:
    blocks = [b for b in text.split("\n\n") if b.startswith("event: final")]
    assert len(blocks) == 1, text
    return json.loads(blocks[0].split("data: ", 1)[1].splitlines()[0])


async def _ephemeral_turn(e: Env, history: list[dict[str, Any]], text: str = "hola"):
    for agent in e.app.state.ephemerals._agents.values():
        agent.run_agent = EphemeralAgent()
    return await e.http.post(
        "/v1/ephemeral/turn",
        json={
            "agent_id": "dev",
            "eph_id": "eph-0123456789",
            "historial": history,
            "estado": None,
            "texto": text,
        },
        headers=e.headers,
    )


async def test_first_ephemeral_turn_returns_title_in_final(env: Env) -> None:
    r = await _ephemeral_turn(env, [], "dame una receta de tortilla")

    assert r.status_code == 200
    assert _final(r.text)["titulo"] == "Receta de tortilla"
    assert "dame una receta de tortilla" in env.llm.calls[0]["messages"][0].content


async def test_later_ephemeral_turn_carries_no_title(env: Env) -> None:
    previous = [
        {"role": "user", "content": "uno"},
        {"role": "assistant", "content": "dos"},
    ]

    r = await _ephemeral_turn(env, previous)

    assert "titulo" not in _final(r.text)
    assert env.llm.calls == []


async def test_ephemeral_title_is_not_saved_anywhere(env: Env) -> None:
    await _ephemeral_turn(env, [])

    await env.history.load_page("dev", "gateway", "x", None, 1)  # crea el esquema
    assert env.query(env.db_history, "SELECT COUNT(*) FROM history") == [(0,)]
    assert await env.app.state.sessions.events_since("marta", 0) == []
    assert await env.app.state.sessions.list_items("marta") == []


async def test_if_llm_fails_ephemeral_final_comes_out_without_title(env: Env) -> None:
    env.llm.error = RuntimeError("x")

    r = await _ephemeral_turn(env, [])

    assert r.status_code == 200
    assert "titulo" not in _final(r.text)


async def test_title_does_not_carry_server_paths(env: Env) -> None:
    from datetime import datetime, timezone

    from inaki.channels.gateway.files import File

    sid = await env.create_session()
    path = "/ws/gateway/abc123.png"
    await env.app.state.files.register(
        File(
            file_id="f1",
            user_id="marta",
            session_id=sid,
            agent_id="dev",
            path=path,
            name="foto.png",
            mime="image/png",
            sha256="abc123",
            size=3,
            created=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
    )
    env.llm.text = f"Foto {path}"  # un LLM de títulos que repite la ruta

    assert (await env.send(sid, "mirá esto")).status_code == 202
    await env.wait_for()

    assert await _title(env, sid) == "Foto file:f1"
    (updated,) = _titled(env)
    assert "/ws/" not in updated["session"]["titulo"]
