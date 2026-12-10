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

from inaki.channels.gateway.titulos import TITULO_MAXIMO, generar_titulo, sanear_titulo
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.run_agent import TurnoInyectado
from inaki.shared.message import Message, Role
from tests.channels.gateway.fabrica import Entorno, LLMFalso, construir
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def entorno(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Entorno]:
    async with construir(tmp_path, fake_identity_gate) as e:
        yield e


async def _titulo(e: Entorno, sid: str) -> str | None:
    sesion = await e.app.state.sesiones.obtener("marta", sid)
    return sesion.titulo if sesion else None


# --- saneado ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("crudo", "esperado"),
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
def test_sanear_titulo(crudo: str, esperado: str | None) -> None:
    assert sanear_titulo(crudo) == esperado


def test_sanear_titulo_acota_la_longitud() -> None:
    largo = "palabra " * 40
    titulo = sanear_titulo(largo)
    assert titulo is not None
    assert len(titulo) <= TITULO_MAXIMO
    assert not titulo.endswith(" ")


async def test_generar_titulo_pide_el_titulo_en_ingles_sin_tools() -> None:
    llm = LLMFalso('"Viaje a Lisboa"')

    titulo = await generar_titulo(llm, "¿Qué ver en Lisboa?", "Mucho.")  # type: ignore[arg-type]

    assert titulo == "Viaje a Lisboa"
    llamada = llm.llamadas[0]
    assert llamada["tools"] is None
    assert "title" in llamada["system_prompt"].lower()
    assert "same language" in llamada["system_prompt"].lower()
    assert "Lisboa" in llamada["messages"][0].content


async def test_generar_titulo_sin_llm_o_con_fallo_es_none_y_solo_loguea_la_clase(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = LLMFalso()
    llm.error = RuntimeError("contenido-secreto-del-provider")

    with caplog.at_level(logging.DEBUG):
        assert await generar_titulo(llm, "u", "a") is None  # type: ignore[arg-type]
        assert await generar_titulo(None, "u", "a") is None

    assert "contenido-secreto" not in caplog.text
    assert "RuntimeError" in caplog.text


# --- persistente ----------------------------------------------------------------------


async def test_el_primer_turno_titula_la_sesion_despues_de_turn_finished(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    entorno.llm.puerta = asyncio.Event()  # retiene el título: el cierre no puede esperarlo
    entorno.eventos.clear()

    assert (await entorno.enviar(sid, "dame una receta de tortilla")).status_code == 202
    for _ in range(100):
        if "turn.finished" in entorno.tipos():
            break
        await asyncio.sleep(0.01)

    assert "turn.finished" in entorno.tipos()
    assert "session.updated" not in entorno.tipos()
    assert await _titulo(entorno, sid) is None

    entorno.llm.puerta.set()
    await entorno.esperar()

    tipos = entorno.tipos()
    assert tipos.index("session.updated") > tipos.index("turn.finished")
    assert await _titulo(entorno, sid) == "Receta de tortilla"
    actualizado = next(p for t, p in entorno.eventos if t == "session.updated")
    assert actualizado["session"]["session_id"] == sid
    assert actualizado["session"]["titulo"] == "Receta de tortilla"
    guardados = await entorno.app.state.sesiones.eventos_desde("marta", 0)
    assert "session.updated" in [e.tipo for e in guardados]  # durable
    # La pregunta lleva el primer mensaje del usuario y la respuesta.
    contenido = entorno.llm.llamadas[0]["messages"][0].content
    assert "dame una receta de tortilla" in contenido
    assert "hola humano" in contenido


async def test_una_sesion_renombrada_no_se_retitula(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.http.patch(
        f"/v1/sessions/{sid}", json={"titulo": "Mi título"}, headers=entorno.headers
    )
    assert r.status_code == 200

    await entorno.enviar(sid)
    await entorno.esperar()

    assert await _titulo(entorno, sid) == "Mi título"
    assert entorno.llm.llamadas == []


async def test_un_renombrado_durante_la_llamada_al_llm_gana(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    entorno.llm.puerta = asyncio.Event()
    await entorno.enviar(sid)
    for _ in range(100):
        if entorno.llm.llamadas:
            break
        await asyncio.sleep(0.01)
    await entorno.http.patch(f"/v1/sessions/{sid}", json={"titulo": "Mío"}, headers=entorno.headers)

    entorno.llm.puerta.set()
    await entorno.esperar()

    assert await _titulo(entorno, sid) == "Mío"


async def test_el_segundo_turno_no_vuelve_a_titular(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid, "uno")
    await entorno.esperar()
    await entorno.enviar(sid, "dos")
    await entorno.esperar()

    assert len(entorno.llm.llamadas) == 1


async def test_si_el_llm_falla_no_hay_titulo_ni_se_rompe_el_turno(
    entorno: Entorno, caplog: pytest.LogCaptureFixture
) -> None:
    sid = await entorno.crear_sesion()
    entorno.llm.error = RuntimeError("contenido-secreto")
    entorno.eventos.clear()

    with caplog.at_level(logging.DEBUG):
        await entorno.enviar(sid)
        await entorno.esperar()

    assert await _titulo(entorno, sid) is None
    assert "turn.finished" in entorno.tipos()
    assert "session.updated" not in entorno.tipos()
    assert "contenido-secreto" not in caplog.text


async def test_un_titulo_vacio_tras_sanear_no_se_guarda(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    entorno.llm.texto = '""'

    await entorno.enviar(sid)
    await entorno.esperar()

    assert await _titulo(entorno, sid) is None


async def test_la_bandeja_no_se_titula(entorno: Entorno) -> None:
    r = await entorno.http.get("/v1/sessions", headers=entorno.headers)
    bandeja = next(
        s for s in r.json()["sesiones"] if s["tipo"] == "bandeja" and s["agent_id"] == "dev"
    )

    await entorno.enviar(bandeja["session_id"])
    await entorno.esperar()

    assert await _titulo(entorno, bandeja["session_id"]) == "Bandeja"
    assert entorno.llm.llamadas == []


async def test_un_agente_sin_llm_no_titula(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate
) -> None:
    async with construir(tmp_path, fake_identity_gate, con_llm=False) as e:
        sid = await e.crear_sesion()
        await e.enviar(sid)
        await e.esperar()
        assert await _titulo(e, sid) is None


async def test_borrar_la_sesion_mientras_se_titula_no_la_resucita(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    entorno.llm.puerta = asyncio.Event()
    await entorno.enviar(sid)
    for _ in range(100):
        if entorno.llm.llamadas:
            break
        await asyncio.sleep(0.01)
    assert (await entorno.borrar(sid, "no")).status_code == 200
    entorno.eventos.clear()

    entorno.llm.puerta.set()
    await entorno.esperar()

    assert await entorno.app.state.sesiones.obtener("marta", sid) is None
    assert "session.updated" not in entorno.tipos()


# --- efímera ----------------------------------------------------------------------------


class AgenteEfimero:
    def __init__(self, respuesta: str = "hola humano") -> None:
        self.respuesta = respuesta
        self.llamadas: list[dict[str, Any]] = []

    async def execute_inyectado(self, **kw: Any) -> TurnoInyectado:
        self.llamadas.append(kw)
        return TurnoInyectado(
            respuesta=self.respuesta,
            mensajes_nuevos=[
                Message(role=Role.USER, content=kw["user_input"]),
                Message(role=Role.ASSISTANT, content=self.respuesta),
            ],
            estado=ConversationState(),
        )


def _final(texto: str) -> dict[str, Any]:
    bloques = [b for b in texto.split("\n\n") if b.startswith("event: final")]
    assert len(bloques) == 1, texto
    return json.loads(bloques[0].split("data: ", 1)[1].splitlines()[0])


async def _turno_efimero(e: Entorno, historial: list[dict[str, Any]], texto: str = "hola"):
    for agente in e.app.state.efimeros._agentes.values():
        agente.run_agent = AgenteEfimero()
    return await e.http.post(
        "/v1/ephemeral/turn",
        json={
            "agent_id": "dev",
            "eph_id": "eph-0123456789",
            "historial": historial,
            "estado": None,
            "texto": texto,
        },
        headers=e.headers,
    )


async def test_el_primer_turno_efimero_devuelve_el_titulo_en_el_final(entorno: Entorno) -> None:
    r = await _turno_efimero(entorno, [], "dame una receta de tortilla")

    assert r.status_code == 200
    assert _final(r.text)["titulo"] == "Receta de tortilla"
    assert "dame una receta de tortilla" in entorno.llm.llamadas[0]["messages"][0].content


async def test_un_turno_efimero_posterior_no_lleva_titulo(entorno: Entorno) -> None:
    previo = [
        {"role": "user", "content": "uno"},
        {"role": "assistant", "content": "dos"},
    ]

    r = await _turno_efimero(entorno, previo)

    assert "titulo" not in _final(r.text)
    assert entorno.llm.llamadas == []


async def test_el_titulo_efimero_no_se_guarda_en_ninguna_parte(entorno: Entorno) -> None:
    await _turno_efimero(entorno, [])

    await entorno.historial.load_page("dev", "gateway", "x", None, 1)  # crea el esquema
    assert entorno.consulta(entorno.db_history, "SELECT COUNT(*) FROM history") == [(0,)]
    assert await entorno.app.state.sesiones.eventos_desde("marta", 0) == []
    assert await entorno.app.state.sesiones.listar("marta") == []


async def test_si_el_llm_falla_el_final_efimero_sale_sin_titulo(entorno: Entorno) -> None:
    entorno.llm.error = RuntimeError("x")

    r = await _turno_efimero(entorno, [])

    assert r.status_code == 200
    assert "titulo" not in _final(r.text)


async def test_el_titulo_no_lleva_rutas_del_servidor(entorno: Entorno) -> None:
    from datetime import datetime, timezone

    from inaki.channels.gateway.ficheros import Fichero

    sid = await entorno.crear_sesion()
    ruta = "/ws/gateway/abc123.png"
    await entorno.app.state.ficheros.registrar(
        Fichero(
            file_id="f1",
            usuario_id="marta",
            session_id=sid,
            agent_id="dev",
            ruta=ruta,
            nombre="foto.png",
            mime="image/png",
            sha256="abc123",
            tamano=3,
            creado=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
    )
    entorno.llm.texto = f"Foto {ruta}"  # un LLM de títulos que repite la ruta

    assert (await entorno.enviar(sid, "mirá esto")).status_code == 202
    await entorno.esperar()

    assert await _titulo(entorno, sid) == "Foto file:f1"
    actualizado = next(p for t, p in entorno.eventos if t == "session.updated")
    assert "/ws/" not in actualizado["session"]["titulo"]
