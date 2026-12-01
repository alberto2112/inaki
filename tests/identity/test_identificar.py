"""Tests de ``IdentificarUseCase`` — UID-8..11, IG-5, UM-6, CI-7, CI-12."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import OrigenToken, TokenDeRegistro, generar_token
from inaki.identity.domain.usuario import Usuario, Vinculo
from inaki.identity.rate_limit import LimitadorDeCanjes
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.identificar import IdentificarUseCase
from inaki.kernel.domain.identity import Rol
from inaki.shared.errors import CanjesAgotadosError, TokenInvalidoError

AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


class _Entrega:
    def __init__(self, falla: bool = False) -> None:
        self.enviados: list[tuple[str, str, str]] = []
        self.falla = falla

    async def enviar(self, destino: str, texto: str, *, agent_id: str) -> None:
        if self.falla:
            raise RuntimeError("canal caído")
        self.enviados.append((destino, texto, agent_id))


class _Reetiquetador:
    def __init__(self, falla: bool = False) -> None:
        self.vinculos: list[Vinculo] = []
        self.falla = falla

    async def execute(self, vinculo: Vinculo) -> bool:
        if self.falla:
            raise RuntimeError("memoria caída")
        self.vinculos.append(vinculo)
        return True


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


def _armar(store, *, entrega=None, reetiquetador=None, limitador=None) -> IdentificarUseCase:
    return IdentificarUseCase(
        store=store,
        limitador=limitador or LimitadorDeCanjes(maximo_fallidos=5),
        reetiquetador=reetiquetador or _Reetiquetador(),
        entrega=entrega or _Entrega(),
        reloj=lambda: AHORA,
    )


async def _alta_con_token(store, slug: str = "alberto", rol: Rol = Rol.OPERADOR):
    await store.crear_usuario(Usuario(id=slug, nombre="Alberto", rol=rol, creado_en=AHORA))
    generado = generar_token()
    await store.emitir_token(
        TokenDeRegistro(
            sha256=generado.sha256,
            usuario_id=slug,
            origen=OrigenToken.INVITACION,
            creado_en=AHORA,
            expira=AHORA + timedelta(hours=24),
        )
    )
    return generado.mostrar()


async def test_resolver_vinculado(store) -> None:
    uc = _armar(store)
    token = await _alta_con_token(store)
    await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")

    resuelto = await uc.resolver("telegram", "1")

    assert resuelto is not None
    assert (resuelto.usuario_id, resuelto.rol) == ("alberto", Rol.OPERADOR)
    assert await uc.resolver("telegram", "2") is None


async def test_resolver_revocado_none(store) -> None:
    uc = _armar(store)
    token = await _alta_con_token(store)
    await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")

    await store.revocar_usuario("alberto", AHORA)

    assert await uc.resolver("telegram", "1") is None


async def test_canje_ok(store) -> None:
    reetiquetador = _Reetiquetador()
    uc = _armar(store, reetiquetador=reetiquetador)
    token = await _alta_con_token(store)

    resuelto = await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")

    assert resuelto.usuario_id == "alberto"
    assert [(v.canal, v.id_externo, v.etiqueta) for v in reetiquetador.vinculos] == [
        ("telegram", "1", "@beto")
    ]


async def test_canje_invalido_levanta(store) -> None:
    uc = _armar(store)

    with pytest.raises(TokenInvalidoError):
        await uc.canjear("ABCD-EFGH", "telegram", "1", "x", agent_id="a1")
    with pytest.raises(TokenInvalidoError):  # ni forma de token
        await uc.canjear("hola, qué tal", "telegram", "1", "x", agent_id="a1")


async def test_canjes_agotados_levanta(store) -> None:
    uc = _armar(store)
    for _ in range(5):
        with pytest.raises(TokenInvalidoError):
            await uc.canjear("ABCD-EFGH", "telegram", "1", "x", agent_id="a1")

    assert await uc.esta_bloqueado("telegram", "1") is True
    token = await _alta_con_token(store)
    # El 6º intento no se valida: ni siquiera uno correcto.
    with pytest.raises(CanjesAgotadosError):
        await uc.canjear(token, "telegram", "1", "x", agent_id="a2")
    assert await uc.resolver("telegram", "1") is None
    assert await uc.esta_bloqueado("telegram", "otro") is False


async def test_aviso_por_otras_puertas_sin_historial(store) -> None:
    entrega = _Entrega()
    uc = _armar(store, entrega=entrega)
    token = await _alta_con_token(store)
    await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")
    assert entrega.enviados == []  # primer vínculo: no hay otras puertas

    generado = generar_token()
    await store.emitir_token(
        TokenDeRegistro(
            sha256=generado.sha256,
            usuario_id="alberto",
            origen=OrigenToken.INVITACION,
            creado_en=AHORA,
            expira=AHORA + timedelta(hours=24),
        )
    )
    await uc.canjear(generado.mostrar(), "android", "tel", "Pixel", agent_id="a2")

    # Avisa por la puerta VIEJA, con el agente por el que entró el canje, y solo a ella.
    assert [(d, a) for d, _, a in entrega.enviados] == [("telegram:1", "a2")]
    assert "android" in entrega.enviados[0][1]


async def test_primer_vinculo_no_avisa(store) -> None:
    entrega = _Entrega()
    uc = _armar(store, entrega=entrega)
    token = await _alta_con_token(store)

    await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")

    assert entrega.enviados == []


async def test_aviso_falla_warning_y_vinculo_vigente(store, caplog) -> None:
    uc = _armar(store, entrega=_Entrega(falla=True))
    await uc.canjear(await _alta_con_token(store), "telegram", "1", "@beto", agent_id="a1")
    generado = generar_token()
    await store.emitir_token(
        TokenDeRegistro(
            sha256=generado.sha256,
            usuario_id="alberto",
            origen=OrigenToken.INVITACION,
            creado_en=AHORA,
            expira=AHORA + timedelta(hours=24),
        )
    )

    with caplog.at_level(logging.WARNING):
        resuelto = await uc.canjear(generado.mostrar(), "android", "tel", "Pixel", agent_id="a1")

    assert resuelto.usuario_id == "alberto"
    assert await uc.resolver("android", "tel") is not None
    assert any(
        r.levelno == logging.WARNING and "telegram:1" in r.getMessage() for r in caplog.records
    )


async def test_reetiquetado_falla_no_deshace(store, caplog) -> None:
    uc = _armar(store, reetiquetador=_Reetiquetador(falla=True))
    token = await _alta_con_token(store)

    with caplog.at_level(logging.ERROR):
        resuelto = await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")

    assert resuelto.usuario_id == "alberto"
    assert await uc.resolver("telegram", "1") is not None
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


async def test_token_no_aparece_en_logs(store, caplog) -> None:
    uc = _armar(
        store,
        entrega=_Entrega(falla=True),
        reetiquetador=_Reetiquetador(falla=True),
    )
    token = await _alta_con_token(store)
    await uc.canjear(token, "telegram", "1", "@beto", agent_id="a1")
    segundo = generar_token()
    await store.emitir_token(
        TokenDeRegistro(
            sha256=segundo.sha256,
            usuario_id="alberto",
            origen=OrigenToken.INVITACION,
            creado_en=AHORA,
            expira=AHORA + timedelta(hours=24),
        )
    )
    malo = "ZZZZ-2222"

    with caplog.at_level(logging.DEBUG):
        await uc.canjear(segundo.mostrar(), "android", "t", "P", agent_id="a1")
        with pytest.raises(TokenInvalidoError) as exc:
            await uc.canjear(malo, "telegram", "9", "x", agent_id="a1")
        with pytest.raises(TokenInvalidoError) as exc2:
            await uc.canjear(token, "telegram", "9", "x", agent_id="a1")  # ya usado

    for secreto in (token, segundo.mostrar(), malo):
        plano = secreto.replace("-", "")
        assert secreto not in caplog.text and plano not in caplog.text
        assert secreto not in str(exc.value) + str(exc2.value)
        assert plano not in str(exc.value) + str(exc2.value)


async def test_rafaga_concurrente_no_supera_el_tope(store) -> None:
    """Intentos simultáneos desde una puerta (Telegram corre con concurrent_updates):
    solo ``maximo_fallidos`` llegan a validarse; el resto se corta sin validar."""
    import asyncio

    uc = _armar(store)

    resultados = await asyncio.gather(
        *(uc.canjear("ABCD-EFGH", "telegram", "1", "x", agent_id="a1") for _ in range(20)),
        return_exceptions=True,
    )

    invalidos = [r for r in resultados if isinstance(r, TokenInvalidoError)]
    agotados = [r for r in resultados if isinstance(r, CanjesAgotadosError)]
    assert (len(invalidos), len(agotados)) == (5, 15)


async def test_canje_correcto_no_gasta_cupo(store) -> None:
    """El intento se reserva mientras se valida, pero uno correcto lo devuelve."""
    uc = _armar(store, limitador=LimitadorDeCanjes(maximo_fallidos=1))
    token = await _alta_con_token(store)

    await uc.canjear(token, "telegram", "1", "x", agent_id="a1")

    assert await uc.esta_bloqueado("telegram", "1") is False
    with pytest.raises(TokenInvalidoError):  # todavía le queda su único intento
        await uc.canjear("ABCD-EFGH", "telegram", "1", "x", agent_id="a1")
