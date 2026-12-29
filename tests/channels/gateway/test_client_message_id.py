"""``client_message_id``: el id que la app le pone a un mensaje ANTES de enviarlo.

Con él la app reconoce su mensaje cuando vuelve (evento, historial) y un reenvío del mismo
mensaje no se guarda ni se responde dos veces. App real, ``history.db`` real y agente falso.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from inaki import __version__
from inaki.app.settings import build_run_agent_settings
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.message import Role
from tests.channels.gateway.factory import Env, build
from tests.conftest import FakeIdentityGate

CMID = "7f3a9c1e-0000-4000-8000-000000000001"
OTHER = "7f3a9c1e-0000-4000-8000-000000000002"


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate, delete_wait=0.3) as e:
        yield e


async def _send(e: Env, sid: str, text: str = "hola", **extra: Any) -> httpx.Response:
    return await e.http.post(
        f"/v1/sessions/{sid}/messages", json={"texto": text, **extra}, headers=e.headers
    )


async def _users(e: Env, sid: str) -> list[tuple[int, str]]:
    page = await e.history.load_page("dev", "gateway", sid, None, 50)
    return [(i, m.content) for i, m in reversed(page) if m.role is Role.USER]


def _created(e: Env) -> list[dict[str, Any]]:
    return [p["message"] for t, p in e.events if t == "message.created"]


# --- ida y vuelta --------------------------------------------------------------------


async def test_the_id_comes_back_in_the_reply_the_event_and_the_history(env: Env) -> None:
    sid = await env.create_session()
    env.events.clear()

    r = await _send(env, sid, client_message_id=CMID)
    await env.wait_for()

    ((row_id, _),) = await _users(env, sid)
    assert r.status_code == 202
    assert r.json() == {"estado": "iniciado", "mensaje_id": row_id, "client_message_id": CMID}
    user, assistant = _created(env)
    assert (user["id"], user["client_message_id"]) == (row_id, CMID)
    assert "client_message_id" not in assistant
    page = (await env.http.get(f"/v1/sessions/{sid}/messages", headers=env.headers)).json()
    by_role = {m["role"]: m for m in page["mensajes"]}
    assert by_role["user"]["client_message_id"] == CMID
    assert "client_message_id" not in by_role["assistant"]


async def test_without_the_id_the_reply_and_the_messages_stay_as_they_were(env: Env) -> None:
    sid = await env.create_session()
    env.events.clear()

    r = await _send(env, sid)
    await env.wait_for()

    assert r.json() == {"estado": "iniciado"}
    page = (await env.http.get(f"/v1/sessions/{sid}/messages", headers=env.headers)).json()
    assert all("client_message_id" not in m for m in [*_created(env), *page["mensajes"]])


async def test_me_says_the_server_takes_the_id(env: Env) -> None:
    """La app lo mira antes de mandarlo: un servidor viejo rechaza el campo con 422."""
    r = await env.http.get("/v1/me", headers=env.headers)
    assert "client_message_id" in r.json()["capacidades"]


# --- el mensaje se guarda antes de anunciarse ----------------------------------------


async def test_a_text_message_is_in_the_history_when_it_is_announced(env: Env) -> None:
    sid = await env.create_session()
    env.run_agent.wait = asyncio.Event()

    r = await _send(env, sid, "sigo acá")

    assert r.status_code == 202
    await env.run_agent.has_started.wait()
    page = (await env.http.get(f"/v1/sessions/{sid}/messages", headers=env.headers)).json()
    (message,) = page["mensajes"]
    assert message["content"] == "sigo acá"
    assert _created(env)[-1]["id"] == message["id"]
    env.run_agent.wait.set()
    await env.wait_for()
    assert [text for _, text in await _users(env, sid)] == ["sigo acá"]


@pytest.fixture
def real_kernel(
    env: Env,
    agent_config: Any,
    mock_llm: Any,
    mock_memory: Any,
    mock_embedder: Any,
    mock_skills: Any,
    mock_tools: Any,
) -> Any:
    """El kernel de verdad sobre el ``history.db`` del ``env``; devuelve su LLM falso."""
    agent_config.id = "dev"
    env.app.state.turns._agents["dev"].run_agent = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=env.history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
        scope_registry=env.registry,
    )
    return mock_llm


def _seen(llm: Any, call: int = -1) -> list[tuple[str, str]]:
    """``(rol, contenido)`` de los mensajes que recibió el LLM en esa llamada."""
    args = llm.complete.await_args_list[call]
    messages = args.kwargs.get("messages") or args.args[0]
    return [(m.role.value, m.content) for m in messages]


async def test_the_model_reads_the_message_once_and_it_is_kept_once(
    env: Env, real_kernel: Any
) -> None:
    sid = await env.create_session()
    for text in ("uno", "dos"):
        await _send(env, sid, text)
        await env.wait_for()

    assert [m for m in _seen(real_kernel) if m[0] == "user"] == [("user", "uno"), ("user", "dos")]
    assert [text for _, text in await _users(env, sid)] == ["uno", "dos"]


@pytest.mark.parametrize("intruder", ["/help", "y otra cosa"])
async def test_what_lands_before_the_turn_reads_the_history_does_not_swallow_it(
    env: Env, real_kernel: Any, monkeypatch: pytest.MonkeyPatch, intruder: str
) -> None:
    """La respuesta de un comando (o otro mensaje) entra entre guardar y cargar el historial."""
    sid = await env.create_session()
    load, gate, inside = env.history.load, asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> Any:
        inside.set()
        await gate.wait()
        return await load(*args, **kwargs)

    monkeypatch.setattr(env.history, "load", held)
    await _send(env, sid, "pregunta")
    await inside.wait()
    await _send(env, sid, intruder)
    gate.set()
    await env.wait_for()

    seen = [text for _, text in _seen(real_kernel)]
    assert seen.count("pregunta") == 1
    assert seen.count("y otra cosa") == (1 if intruder == "y otra cosa" else 0)
    assert _created(env)[-1]["role"] == "assistant"
    assert env.kinds().count("turn.finished") == 1


async def _post_files_deposit(e: Env, sid: str, file: tuple[str, bytes, str]) -> None:
    r = await e.http.post(
        f"/v1/sessions/{sid}/messages", files=[("files[]", file)], headers=e.headers
    )
    assert r.json()["estado"] == "depositado", r.text


async def _post_files(e: Env, sid: str, text: str, *files: tuple[str, bytes, str]) -> None:
    parts: list[Any] = [("texto", (None, text)), *(("files[]", f) for f in files)]
    r = await e.http.post(f"/v1/sessions/{sid}/messages", files=parts, headers=e.headers)
    assert r.json()["estado"] == "iniciado", r.text


@pytest.mark.parametrize("intruder", ["/help", "y otra cosa"])
async def test_what_lands_while_a_photo_is_analyzed_does_not_swallow_its_turn(
    env: Env, real_kernel: Any, intruder: str
) -> None:
    sid = await env.create_session()
    gate, inside = asyncio.Event(), asyncio.Event()

    class SlowPhoto:
        async def execute(self, **_: Any) -> SimpleNamespace:
            inside.set()
            await gate.wait()
            return SimpleNamespace(text_context="un gato", should_skip_run_agent=False)

    env.app.state.turns._agents["dev"].process_photo = SlowPhoto()
    await _post_files(env, sid, "¿qué es?", ("gato.jpg", b"\xff\xd8\xff\xe0", "image/jpeg"))
    await inside.wait()
    await _send(env, sid, intruder)
    gate.set()
    await env.wait_for()

    assert real_kernel.complete.await_count >= 1
    seen = "\n".join(text for _, text in _seen(real_kernel))
    assert (seen.count("¿qué es?"), seen.count("un gato")) == (1, 1)
    assert seen.count("y otra cosa") == (1 if intruder == "y otra cosa" else 0)


async def test_a_command_reply_does_not_swallow_the_turn_of_an_album(
    env: Env, real_kernel: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await env.create_session()
    pdf = "application/pdf"
    await _post_files_deposit(env, sid, ("antes.pdf", b"%PDF0", pdf))
    load, gate, inside = env.history.load, asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> Any:
        inside.set()
        await gate.wait()
        return await load(*args, **kwargs)

    monkeypatch.setattr(env.history, "load", held)
    await _post_files(env, sid, "resumí", ("a.pdf", b"%PDF1", pdf), ("b.pdf", b"%PDF2", pdf))
    await inside.wait()
    await _send(env, sid, "/help")
    gate.set()
    await env.wait_for()

    assert real_kernel.complete.await_count == 1
    # El turno sigue respondiendo a todo lo pendiente: también al fichero que quedó antes.
    role, content = _seen(real_kernel)[0]
    assert (role, content.count("antes.pdf"), content.count("@album")) == ("user", 1, 1)


# --- reenvíos ------------------------------------------------------------------------


async def test_the_same_message_sent_again_is_not_kept_nor_answered_twice(env: Env) -> None:
    sid = await env.create_session()
    first = (await _send(env, sid, client_message_id=CMID)).json()
    await env.wait_for()
    env.events.clear()

    r = await _send(env, sid, client_message_id=CMID)
    await env.wait_for()

    assert r.status_code == 202
    assert r.json() == {
        "estado": "duplicado",
        "mensaje_id": first["mensaje_id"],
        "client_message_id": CMID,
    }
    assert len(await _users(env, sid)) == 1
    assert env.events == []


async def test_two_equal_texts_with_different_ids_are_two_messages(env: Env) -> None:
    sid = await env.create_session()
    for cmid in (CMID, OTHER):
        assert (await _send(env, sid, "sí", client_message_id=cmid)).json()["estado"] == "iniciado"
        await env.wait_for()

    assert [text for _, text in await _users(env, sid)] == ["sí", "sí"]


async def test_the_same_message_sent_twice_at_once_runs_one_turn(env: Env) -> None:
    sid = await env.create_session()

    replies = await asyncio.gather(*(_send(env, sid, client_message_id=CMID) for _ in range(5)))
    await env.wait_for()

    assert sorted(r.json()["estado"] for r in replies) == ["duplicado"] * 4 + ["iniciado"]
    assert len({r.json()["mensaje_id"] for r in replies}) == 1
    assert len(await _users(env, sid)) == 1
    assert [t for t, _ in env.events].count("turn.started") == 1


async def test_the_id_belongs_to_its_session(env: Env) -> None:
    one, two = await env.create_session(), await env.create_session()
    for sid in (one, two):
        assert (await _send(env, sid, client_message_id=CMID)).json()["estado"] == "iniciado"
        await env.wait_for()
        assert len(await _users(env, sid)) == 1


async def test_a_message_queued_in_a_running_turn_is_recognised_too(env: Env) -> None:
    sid = await env.create_session()
    env.run_agent.wait = asyncio.Event()
    await _send(env, sid, "primero")
    await env.run_agent.has_started.wait()

    queued = (await _send(env, sid, "segundo", client_message_id=CMID)).json()
    again = (await _send(env, sid, "segundo", client_message_id=CMID)).json()
    env.run_agent.wait.set()
    await env.wait_for()

    assert (queued["estado"], again["estado"]) == ("encolado", "duplicado")
    assert queued["mensaje_id"] == again["mensaje_id"]
    assert [text for _, text in await _users(env, sid)] == ["primero", "segundo"]


async def test_a_rewind_sent_again_erases_nothing(env: Env) -> None:
    sid = await env.create_session()
    await _send(env, sid, "uno")
    await env.wait_for()
    ((from_id, _),) = await _users(env, sid)
    body = {"rebobinar_desde": from_id, "client_message_id": CMID}
    assert (await _send(env, sid, "uno bis", **body)).json()["estado"] == "iniciado"
    await env.wait_for()
    env.events.clear()

    r = await _send(env, sid, "uno bis", **body)
    await env.wait_for()

    assert (r.status_code, r.json()["estado"]) == (202, "duplicado")
    assert [text for _, text in await _users(env, sid)] == ["uno bis"]
    assert env.events == []


async def test_a_command_sent_again_does_not_run_again(env: Env) -> None:
    sid = await env.create_session()
    first = (await _send(env, sid, "/help", client_message_id=CMID)).json()
    again = (await _send(env, sid, "/help", client_message_id=CMID)).json()

    assert (first["estado"], again["estado"]) == ("comando", "duplicado")
    assert first["mensaje_id"] == again["mensaje_id"]
    assert len(await env.history.load_page("dev", "gateway", sid, None, 50)) == 2


async def test_a_message_that_could_not_be_kept_can_be_sent_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await env.create_session()
    append = env.history.append

    async def broken(*_: Any, **__: Any) -> int:
        raise OSError("disco lleno")

    monkeypatch.setattr(env.history, "append", broken)
    with pytest.raises(OSError):
        await _send(env, sid, client_message_id=CMID)
    await env.wait_for()
    assert "turn.started" not in env.kinds()
    monkeypatch.setattr(env.history, "append", append)

    r = await _send(env, sid, client_message_id=CMID)
    await env.wait_for()

    assert r.json()["estado"] == "iniciado"
    assert len(await _users(env, sid)) == 1


# --- validación ----------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", " ", "a b", "x" * 65, "ñ", 7, True, ["a"]])
async def test_an_invalid_id_is_422_and_keeps_nothing(env: Env, value: object) -> None:
    sid = await env.create_session()

    r = await _send(env, sid, client_message_id=value)

    assert (r.status_code, r.json()["error"]) == (422, "solicitud_invalida")
    assert await _users(env, sid) == []


# --- multipart: cada forma de mensaje ------------------------------------------------


@pytest.mark.parametrize(
    ("text", "files"),
    [
        pytest.param("mirá", [("files[]", ("a.pdf", b"%PDF", "application/pdf"))], id="fichero"),
        pytest.param(None, [("files[]", ("a.pdf", b"%PDF", "application/pdf"))], id="deposito"),
        pytest.param(
            "mirá",
            [
                ("files[]", ("a.pdf", b"%PDF1", "application/pdf")),
                ("files[]", ("b.pdf", b"%PDF2", "application/pdf")),
            ],
            id="album",
        ),
        pytest.param(None, [("voz", ("n.ogg", b"OggS", "audio/ogg"))], id="voz"),
    ],
)
async def test_a_message_with_files_sent_again_is_kept_once(
    env: Env, text: str | None, files: list[Any]
) -> None:
    sid = await env.create_session()
    parts = [("client_message_id", (None, CMID)), *files]
    if text is not None:
        parts.append(("texto", (None, text)))

    async def post() -> dict[str, Any]:
        r = await env.http.post(f"/v1/sessions/{sid}/messages", files=parts, headers=env.headers)
        assert r.status_code == 202, r.text
        await env.wait_for()
        return dict(r.json())

    first, again = await post(), await post()

    ((row_id, _),) = await _users(env, sid)
    assert first["estado"] != "duplicado"
    assert first["mensaje_id"] == row_id
    # Un depósito sigue sin leer: el reenvío lo dice.
    unread = {"entrega": "depositado"} if first["estado"] == "depositado" else {}
    assert again == {
        "estado": "duplicado",
        "mensaje_id": row_id,
        "client_message_id": CMID,
        **unread,
    }
    uploads = sum(1 for part in files)
    assert env.query(env.db_gateway, "SELECT COUNT(*) FROM ficheros") == [(uploads,)]


async def test_me_announces_the_server_version(env) -> None:
    r = await env.http.get("/v1/me", headers=env.headers)
    assert r.json()["version"] == __version__

