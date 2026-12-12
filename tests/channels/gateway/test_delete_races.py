"""Borrar una sesión contra lo que corre a su alrededor: un mensaje en vuelo no la resucita,
un turno que escribe durante la espera no se borra sin preguntar, y el guardado deduplicado
no pierde su fichero contra un borrado concurrente."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import FileStore, File, SqliteFiles
from inaki.shared.identity import IdentityScope
from tests.channels.gateway.factory import MARTA, Env, build
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate, delete_wait=0.3) as e:
        yield e


async def _events_with_content(e: Env, sid: str) -> list[str]:
    saved = await e.app.state.sessions.events_since("marta", 0)
    return [x.kind for x in saved if x.payload.get("session_id") == sid]


# --- B1: un mensaje en vuelo no resucita la sesión ----------------------------------------


async def test_launch_turn_with_session_already_deleted_is_404_and_no_writes(
    env: Env,
) -> None:
    sid = await env.create_session()
    stale = await env.app.state.sessions.get("marta", sid)
    assert stale is not None
    assert (await env.delete(sid)).status_code == 200
    env.events.clear()

    with pytest.raises(ErrorApi) as info:
        await env.app.state.turns.start(MARTA, stale, "hola")
    await env.wait_for()

    assert info.value.status == 404
    assert info.value.error == "sesion_no_encontrada"
    assert env.history_rows(sid) == 0
    assert "message.created" not in env.kinds()
    assert "message.created" not in await _events_with_content(env, sid)


async def test_deposit_with_session_already_deleted_is_404_and_no_writes(env: Env) -> None:
    sid = await env.create_session()
    stale = await env.app.state.sessions.get("marta", sid)
    assert stale is not None
    assert (await env.delete(sid)).status_code == 200

    with pytest.raises(ErrorApi) as info:
        await env.app.state.turns.deposit(MARTA, stale, "@file(x)")

    assert info.value.status == 404
    assert env.history_rows(sid) == 0
    assert "message.created" not in await _events_with_content(env, sid)


async def test_with_mark_deletion_set_message_is_409_and_no_writes(
    env: Env,
) -> None:
    sid = await env.create_session()
    env.registry.releases = False
    env.run_agent.wait = asyncio.Event()
    assert (await env.send(sid, "primero")).status_code == 202
    await env.run_agent.has_started.wait()

    deletion = asyncio.create_task(env.delete(sid, "no"))  # espera al turno (0.3 s)
    async with asyncio.timeout(2):
        while not env.app.state.turns.being_deleted("dev", sid):
            await asyncio.sleep(0.005)
    rows_before = env.history_rows(sid)  # la fila del primer mensaje, ya escrita
    assert rows_before == 1
    r = await env.send(sid, "segundo")
    deposit = await env.http.post(
        f"/v1/sessions/{sid}/messages",
        files=[("files", ("a.txt", b"datos", "text/plain"))],
        headers=env.headers,
    )

    assert r.status_code == 409
    assert r.json()["error"] == "sesion_borrandose"
    assert deposit.status_code == 409
    assert deposit.json()["error"] == "sesion_borrandose"
    assert env.history_rows(sid) == rows_before
    assert (await deletion).status_code == 409  # el turno no terminó: no se borró
    assert env.query(env.db_gateway, "SELECT COUNT(*) FROM ficheros")[0][0] == 0
    assert not list((env.workspace / "gateway").glob("*"))

    # El borrado fallido suelta la marca: la sesión vuelve a aceptar mensajes.
    env.run_agent.wait.set()
    await env.wait_for()
    assert (await env.send(sid, "tercero")).status_code == 202
    await env.wait_for()


async def test_post_multipart_slow_against_delete_does_not_leave_nothing(env: Env) -> None:
    sid = await env.create_session()
    continues = asyncio.Event()
    boundary = "xxfronteraxx"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="texto"\r\n\r\nhola\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; '
        'filename="a.txt"\r\nContent-Type: text/plain\r\n\r\ndatos'
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()

    async def body() -> AsyncIterator[bytes]:
        yield head
        await continues.wait()
        yield tail

    async def slow_post() -> httpx.Response:
        return await env.http.post(
            f"/v1/sessions/{sid}/messages",
            content=body(),
            headers={
                **env.headers,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )

    slow = asyncio.create_task(slow_post())
    await asyncio.sleep(0.1)  # la ruta ya validó la sesión y está leyendo el cuerpo
    deletion = await env.delete(sid)
    assert deletion.status_code == 200
    continues.set()
    r = await slow
    await env.wait_for()

    assert r.status_code == 404
    assert env.history_rows(sid) == 0
    assert "message.created" not in await _events_with_content(env, sid)
    assert env.query(env.db_gateway, "SELECT COUNT(*) FROM ficheros")[0][0] == 0
    assert not list((env.workspace / "gateway").glob("*"))


async def test_file_saved_stops_message_rejected_discards_with_its_orphan(
    env: Env,
) -> None:
    """La subida ya guardó el fichero (y su fila) cuando el lanzamiento se rechaza."""
    sid = await env.create_session()
    other = await env.create_session()
    file_store = env.app.state.file_store
    ws = str(env.workspace)
    foreign = await file_store.save(
        workspace=ws, user_id="marta", session_id=other, agent_id="dev",
        name="b.txt", mime="text/plain", data=b"compartido",
    )  # fmt: skip
    new_value = await file_store.save(
        workspace=ws, user_id="marta", session_id=sid, agent_id="dev",
        name="b.txt", mime="text/plain", data=b"compartido",
    )  # fmt: skip
    own = await file_store.save(
        workspace=ws, user_id="marta", session_id=sid, agent_id="dev",
        name="c.txt", mime="text/plain", data=b"solo mio",
    )  # fmt: skip

    await file_store.discard(ws, [new_value, own])

    assert Path(foreign.path).exists()  # otra fila lo sigue usando
    assert not Path(own.path).exists()
    assert await file_store.files.get(new_value.file_id) is None
    assert await file_store.files.get(own.file_id) is None


# --- N1: lo que el turno escribe mientras se espera no se borra sin preguntar ------------


async def test_turn_that_writes_during_wait_halts_deletion_with_409(
    env: Env,
) -> None:
    sid = await env.create_session()
    env.run_agent.wait = asyncio.Event()
    assert (await env.send(sid)).status_code == 202
    await env.run_agent.has_started.wait()
    measurements: list[int] = []

    async def pending(conversation: IdentityScope) -> int:
        measurements.append(1)
        # Antes de cancelar el turno no hay nada; el turno, al cerrarse, deja filas.
        return 0 if len(measurements) == 1 else 2

    env.consolidator.pending = pending  # type: ignore[method-assign]

    r = await env.delete(sid)

    assert r.status_code == 409
    assert r.json()["error"] == "sin_consolidar"
    assert r.json()["pendientes"] == 2
    assert env.history_rows(sid) >= 1
    assert await env.app.state.sessions.get("marta", sid) is not None
    # La marca se soltó: la sesión sigue usable.
    assert (await env.send(sid, "sigo")).status_code == 202
    await env.wait_for()


# --- N2: guardar con dedupe contra un borrado concurrente -------------------------------


async def test_save_deduplicated_does_not_lose_its_file_against_deletion_concurrent(
    tmp_path: Path,
) -> None:
    files = SqliteFiles(tmp_path / "gateway.db")
    file_store = FileStore(files)
    ws = str(tmp_path / "ws")
    directory = Path(ws).resolve() / "gateway"
    previous = await file_store.save(
        workspace=ws, user_id="marta", session_id="s1", agent_id="dev",
        name="a.txt", mime="text/plain", data=b"mismo contenido",
    )  # fmt: skip
    between = asyncio.Event()
    keep_going = asyncio.Event()
    register = files.register

    async def slow_register(file: File) -> None:
        between.set()  # el fichero ya está en disco; la fila aún no
        await keep_going.wait()
        await register(file)

    files.register = slow_register  # type: ignore[method-assign]
    saved = asyncio.create_task(
        file_store.save(
            workspace=ws,
            user_id="marta",
            session_id="s2",
            agent_id="dev",
            name="a.txt",
            mime="text/plain",
            data=b"mismo contenido",
        )  # fmt: skip
    )
    await between.wait()
    deletion = asyncio.create_task(files.delete_session_with_disk("marta", "s1", directory))
    await asyncio.sleep(0.1)  # el borrado cuenta y desvincula, o espera al candado
    keep_going.set()
    new_value = await saved
    await deletion

    assert Path(new_value.path).exists()
    assert Path(previous.path) == Path(new_value.path)
    row = await files.get(new_value.file_id)
    assert row is not None and Path(row.path).exists()
    assert datetime.now(timezone.utc) >= row.created
