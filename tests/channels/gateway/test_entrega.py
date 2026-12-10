"""Destinos proactivos del canal gateway: ``GatewayChannelOutbound`` + ``EntregaProactiva``.

Un recordatorio, un ``channel_send`` o un ``bg-N`` llegan por ``send(chat_id=...)``:
``"<usuario>/<sesion>"`` (esa sesión), ``"<usuario>"`` (la Bandeja del agente) o, para
``bg-N``, la ``session_id`` pelada.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.entrega import NOTA_SESION_PERDIDA, EntregaProactiva
from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.servicio import ServicioSesiones
from inaki.channels.gateway.sesiones import TIPO_BANDEJA, TIPO_PERSISTENTE, SqliteSesiones
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Role
from tests.channels.gateway.conftest import agente_falso, vincular_async
from tests.conftest import FakeIdentityGate

MARTA = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)
LUIS = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
AHORA = datetime(2026, 1, 1, tzinfo=timezone.utc)


@dataclass
class Entorno:
    outbound: GatewayChannelOutbound
    entrega: EntregaProactiva
    sesiones: SqliteSesiones
    historial: SQLiteHistoryStore
    eventos: list[tuple[str, dict[str, Any]]]


@pytest.fixture
async def entorno(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, historial: SQLiteHistoryStore
) -> Entorno:
    store = SqliteDispositivos(tmp_path / "gateway.db")
    sesiones = SqliteSesiones(tmp_path / "gateway.db")
    hub = HubEventos(sesiones, retencion_horas=72)
    eventos: list[tuple[str, dict[str, Any]]] = []
    original = hub.publicar

    async def espiar(usuario_id: str, tipo: str, payload: dict[str, Any], durable: bool = False):
        eventos.append((tipo, payload))
        return await original(usuario_id, tipo, payload, durable)  # type: ignore[call-overload]

    hub.publicar = espiar  # type: ignore[method-assign,assignment]
    await vincular_async(store, fake_identity_gate, MARTA, "dev-m", "t1")
    await vincular_async(store, fake_identity_gate, LUIS, "dev-l", "t2")
    entrega = EntregaProactiva(
        sesiones=sesiones,
        servicio=ServicioSesiones(sesiones, hub),
        hub=hub,
        store=store,
        identity_gate=fake_identity_gate,
        agentes={
            "dev": agente_falso("dev", historial),  # type: ignore[dict-item]
            "ana": agente_falso("ana", historial),  # type: ignore[dict-item]
        },
    )
    outbound = GatewayChannelOutbound(
        get_entrega=lambda: entrega, history=historial, agent_id="dev"
    )
    return Entorno(outbound, entrega, sesiones, historial, eventos)


async def _texto(e: Entorno, chat_id: str, texto: str = "recordatorio", **kw: Any) -> None:
    await e.outbound.send(chat_id=chat_id, kind=OutboundKind.TEXT, text=texto, **kw)


async def _persistente(e: Entorno, usuario: str = "marta", agente: str = "dev"):
    return await e.sesiones.crear(usuario, agente, TIPO_PERSISTENTE, None, AHORA)


def test_declara_texto_y_no_muestra_thinking(entorno: Entorno) -> None:
    assert entorno.outbound.channel_name == "gateway"
    assert entorno.outbound.shows_thinking is False
    assert entorno.outbound.capabilities() == set(OutboundKind)


async def test_usuario_barra_sesion_entrega_a_esa_sesion(entorno: Entorno) -> None:
    sesion = await _persistente(entorno)

    await _texto(entorno, f"marta/{sesion.session_id}", "tomá la pastilla")

    (tipo, payload) = entorno.eventos[-1]
    assert tipo == "message.created"
    assert payload["session_id"] == sesion.session_id
    assert payload["message"]["role"] == "assistant"
    assert payload["message"]["content"] == "tomá la pastilla"
    pagina = await entorno.historial.load_page("dev", "gateway", sesion.session_id, None, 10)
    assert [(m.role, m.content) for _, m in pagina] == [(Role.ASSISTANT, "tomá la pastilla")]
    assert payload["message"]["id"] == pagina[0][0]


async def test_usuario_pelado_entrega_a_la_bandeja_del_agente(entorno: Entorno) -> None:
    await _texto(entorno, "marta", "buen día")

    bandeja, _ = await entorno.sesiones.asegurar_bandeja("marta", "dev", AHORA)
    assert bandeja.tipo == TIPO_BANDEJA
    mensajes = [p for t, p in entorno.eventos if t == "message.created"]
    assert [m["session_id"] for m in mensajes] == [bandeja.session_id]
    pagina = await entorno.historial.load_page("dev", "gateway", bandeja.session_id, None, 10)
    assert [m.content for _, m in pagina] == ["buen día"]


async def test_la_primera_entrega_crea_la_bandeja_y_la_anuncia(entorno: Entorno) -> None:
    await _texto(entorno, "marta")

    assert [t for t, _ in entorno.eventos] == ["session.created", "message.created"]


@pytest.mark.parametrize("variante", ["borrada", "ajena", "de_otro_agente"])
async def test_una_sesion_que_no_vale_cae_en_la_bandeja_con_una_nota(
    entorno: Entorno, variante: str
) -> None:
    if variante == "borrada":
        destino = "marta/00000000000000deadbeef"
    elif variante == "ajena":
        destino = f"marta/{(await _persistente(entorno, 'luis')).session_id}"
    else:
        destino = f"marta/{(await _persistente(entorno, 'marta', 'ana')).session_id}"

    await _texto(entorno, destino, "aviso")

    bandeja, _ = await entorno.sesiones.asegurar_bandeja("marta", "dev", AHORA)
    (mensaje,) = [p for t, p in entorno.eventos if t == "message.created"]
    assert mensaje["session_id"] == bandeja.session_id
    assert mensaje["message"]["content"] == f"{NOTA_SESION_PERDIDA}\n\naviso"
    pagina = await entorno.historial.load_page("dev", "gateway", bandeja.session_id, None, 10)
    assert pagina[0][1].content == f"{NOTA_SESION_PERDIDA}\n\naviso"


async def test_la_session_id_pelada_de_un_bg_n_vuelve_a_su_sesion(entorno: Entorno) -> None:
    sesion = await _persistente(entorno)

    await _texto(entorno, sesion.session_id, "[bg-1] listo", record_history=False)

    (mensaje,) = [p for t, p in entorno.eventos if t == "message.created"]
    assert mensaje["session_id"] == sesion.session_id
    assert mensaje["message"]["content"] == "[bg-1] listo"


async def test_una_session_id_pelada_borrada_cae_en_la_bandeja_de_su_dueno(
    entorno: Entorno,
) -> None:
    from inaki.shared.identity import CANAL_USUARIO, IdentityScope

    borrada = "00000000000000deadbeef"  # sin fila en gateway.db, pero con su identidad
    await entorno.historial.save_identity(
        "dev", IdentityScope("gateway", borrada), IdentityScope(CANAL_USUARIO, "marta")
    )

    await _texto(entorno, borrada, "[bg-1] listo", record_history=False)

    bandeja, _ = await entorno.sesiones.asegurar_bandeja("marta", "dev", AHORA)
    (mensaje,) = [p for t, p in entorno.eventos if t == "message.created"]
    assert mensaje["session_id"] == bandeja.session_id
    assert mensaje["message"]["content"] == f"{NOTA_SESION_PERDIDA}\n\n[bg-1] listo"


async def test_un_bg_n_a_una_sesion_borrada_queda_en_la_bandeja_y_limpia_el_scope_muerto(
    entorno: Entorno,
) -> None:
    from inaki.shared.identity import CANAL_USUARIO, IdentityScope
    from inaki.shared.message import Message

    borrada = "00000000000000deadbeef"
    await entorno.historial.save_identity(
        "dev", IdentityScope("gateway", borrada), IdentityScope(CANAL_USUARIO, "marta")
    )
    # El turno de entrega del bg-N persiste su rastro bajo el scope de la sesión borrada.
    for rol, texto in ((Role.USER, "[bg-1] resultado"), (Role.ASSISTANT, "[bg-1] listo")):
        await entorno.historial.append("dev", Message(role=rol, content=texto), "gateway", borrada)

    await _texto(entorno, borrada, "[bg-1] listo", record_history=False)

    assert await entorno.historial.load_page("dev", "gateway", borrada, None, 10) == []
    bandeja, _ = await entorno.sesiones.asegurar_bandeja("marta", "dev", AHORA)
    pagina = await entorno.historial.load_page("dev", "gateway", bandeja.session_id, None, 10)
    contenido = f"{NOTA_SESION_PERDIDA}\n\n[bg-1] listo"
    assert [(m.role, m.content) for _, m in pagina] == [(Role.ASSISTANT, contenido)]
    (mensaje,) = [p for t, p in entorno.eventos if t == "message.created"]
    assert mensaje["message"]["id"] == pagina[0][0]
    # El dueño sigue recuperable para la próxima entrega de esa sesión.
    assert await entorno.historial.load_identity("dev", "gateway", borrada) is not None


async def test_un_destino_con_la_sesion_de_otro_usuario_no_toca_su_historial(
    entorno: Entorno,
) -> None:
    from inaki.shared.message import Message

    ajena = await _persistente(entorno, usuario="luis")
    await entorno.historial.append(
        "dev", Message(role=Role.USER, content="de luis"), "gateway", ajena.session_id
    )

    await _texto(entorno, f"marta/{ajena.session_id}", "x", record_history=False)

    pagina = await entorno.historial.load_page("dev", "gateway", ajena.session_id, None, 10)
    assert [m.content for _, m in pagina] == ["de luis"]


async def test_una_session_id_pelada_sin_identidad_sigue_siendo_un_error(
    entorno: Entorno,
) -> None:
    with pytest.raises(ValueError, match="00000000000000deadbeef"):
        await _texto(entorno, "00000000000000deadbeef", "x", record_history=False)
    assert entorno.eventos == []


async def test_record_history_false_no_escribe_en_history_db(entorno: Entorno) -> None:
    sesion = await _persistente(entorno)

    await _texto(entorno, f"marta/{sesion.session_id}", "x", record_history=False)

    assert [t for t, _ in entorno.eventos] == ["message.created"]
    assert await entorno.historial.load_page("dev", "gateway", sesion.session_id, None, 10) == []


async def test_record_history_false_busca_el_id_de_la_fila_que_persistio_otro(
    entorno: Entorno,
) -> None:
    from inaki.shared.message import Message

    sesion = await _persistente(entorno)
    fila = await entorno.historial.append(
        "dev", Message(role=Role.ASSISTANT, content="ya persistido"), "gateway", sesion.session_id
    )

    await _texto(entorno, f"marta/{sesion.session_id}", "ya persistido", record_history=False)

    assert entorno.eventos[-1][1]["message"]["id"] == fila


async def test_la_entrega_actualiza_la_sesion(entorno: Entorno) -> None:
    sesion = await _persistente(entorno)

    await _texto(entorno, f"marta/{sesion.session_id}")

    despues = await entorno.sesiones.obtener("marta", sesion.session_id)
    assert despues is not None and despues.actualizada > sesion.actualizada


async def test_un_usuario_sin_dispositivo_gateway_es_un_error_claro(entorno: Entorno) -> None:
    with pytest.raises(ValueError, match="fantasma"):
        await _texto(entorno, "fantasma")
    assert entorno.eventos == []


async def test_un_usuario_sin_permiso_sobre_el_agente_es_un_error_claro(entorno: Entorno) -> None:
    sesion = await _persistente(entorno, "luis", "ana")
    luis_en_ana = GatewayChannelOutbound(
        get_entrega=lambda: entorno.entrega, history=entorno.historial, agent_id="ana"
    )

    for destino in ("luis", f"luis/{sesion.session_id}"):
        with pytest.raises(ValueError, match="luis"):
            await luis_en_ana.send(chat_id=destino, kind=OutboundKind.TEXT, text="x")
    assert entorno.eventos == []


async def test_un_agente_que_no_declara_el_canal_es_un_error_claro(entorno: Entorno) -> None:
    otro = GatewayChannelOutbound(
        get_entrega=lambda: entorno.entrega, history=entorno.historial, agent_id="zeta"
    )
    with pytest.raises(ValueError, match="zeta"):
        await otro.send(chat_id="marta", kind=OutboundKind.TEXT, text="x")


async def test_chat_id_vacio_o_malformado(entorno: Entorno) -> None:
    for malo in ("", "  ", "/", "marta/"):
        with pytest.raises(ValueError):
            await _texto(entorno, malo)


async def test_texto_vacio_y_media_sin_fuentes_o_inexistente(entorno: Entorno) -> None:
    with pytest.raises(ValueError, match="texto"):
        await _texto(entorno, "marta", "   ")
    with pytest.raises(ValueError, match="photo"):
        await entorno.outbound.send(chat_id="marta", kind=OutboundKind.PHOTO)
    with pytest.raises(FileNotFoundError):
        await entorno.outbound.send(
            chat_id="marta", kind=OutboundKind.PHOTO, sources=[Path("/x.png")]
        )


async def test_canal_no_disponible_es_runtime_error(entorno: Entorno, historial) -> None:
    sin_canal = GatewayChannelOutbound(get_entrega=lambda: None, history=historial, agent_id="dev")
    with pytest.raises(RuntimeError, match="gateway"):
        await sin_canal.send(chat_id="marta", kind=OutboundKind.TEXT, text="x")
