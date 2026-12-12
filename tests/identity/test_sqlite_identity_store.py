"""Tests del almacén SQLite de identidad (SQLite real, sin mocks)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import OrigenToken, TokenDeRegistro, generar_token
from inaki.identity.domain.usuario import Usuario
from inaki.identity.settings import IdentitySettings
from inaki.kernel.domain.identity import Rol
from inaki.shared.errors import (
    TokenInvalidoError,
    UsuarioNoEncontradoError,
    UsuarioYaExisteError,
)

AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _store(ruta: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(ruta / "identity.db")))


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return _store(tmp_path)


async def _alta(store: SqliteIdentityStore, slug: str = "alberto", rol: Rol = Rol.OPERATOR) -> None:
    await store.crear_usuario(Usuario(id=slug, nombre=slug.title(), rol=rol, creado_en=AHORA))


def _token(
    usuario_id: str = "alberto",
    *,
    expira: datetime | None = None,
    origen: OrigenToken = OrigenToken.INVITACION,
):
    generado = generar_token()
    return generado, TokenDeRegistro(
        sha256=generado.sha256,
        usuario_id=usuario_id,
        origen=origen,
        creado_en=AHORA,
        expira=expira or AHORA + timedelta(hours=24),
    )


def _filas(ruta: Path, sql: str, *params: object) -> list[tuple]:
    with sqlite3.connect(ruta / "identity.db") as conn:
        return conn.execute(sql, params).fetchall()


async def test_alta_duplicada_falla(store: SqliteIdentityStore) -> None:
    await _alta(store)
    with pytest.raises(UsuarioYaExisteError):
        await _alta(store)
    assert len(await store.listar_usuarios()) == 1


async def test_un_solo_token_pendiente(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _alta(store)
    viejo, fila_vieja = _token()
    nuevo, fila_nueva = _token()
    await store.emitir_token(fila_vieja)
    await store.emitir_token(fila_nueva)

    pendientes = _filas(
        tmp_path,
        "SELECT sha256 FROM tokens WHERE usado_en IS NULL AND invalidado_en IS NULL",
    )
    assert pendientes == [(nuevo.sha256,)]
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(viejo.sha256, "telegram", "1", "tg", AHORA)
    usuario, _ = await store.canjear_atomico(nuevo.sha256, "telegram", "1", "tg", AHORA)
    assert usuario.id == "alberto"


async def test_emitir_para_usuario_inexistente_falla(store: SqliteIdentityStore) -> None:
    _, fila = _token("nadie")
    with pytest.raises(UsuarioNoEncontradoError):
        await store.emitir_token(fila)


async def test_token_vencido_no_canjea(store: SqliteIdentityStore) -> None:
    await _alta(store)
    generado, fila = _token(expira=AHORA + timedelta(minutes=15))
    await store.emitir_token(fila)
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(
            generado.sha256, "telegram", "1", "tg", AHORA + timedelta(minutes=16)
        )
    assert await store.resolver("telegram", "1") is None


async def test_token_usado_no_canjea_dos_veces(store: SqliteIdentityStore) -> None:
    await _alta(store)
    generado, fila = _token()
    await store.emitir_token(fila)
    await store.canjear_atomico(generado.sha256, "telegram", "1", "tg", AHORA)
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(generado.sha256, "gateway", "dev-9", "pixel", AHORA)
    assert await store.resolver("gateway", "dev-9") is None


async def test_token_inexistente_no_canjea(store: SqliteIdentityStore) -> None:
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(generar_token().sha256, "telegram", "1", "tg", AHORA)


async def test_vinculo_ocupado_no_consume_token(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _alta(store, "alberto")
    await _alta(store, "ana", Rol.GUEST)
    primero, fila1 = _token("alberto")
    await store.emitir_token(fila1)
    await store.canjear_atomico(primero.sha256, "telegram", "1", "tg", AHORA)

    segundo, fila2 = _token("ana")
    await store.emitir_token(fila2)
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(segundo.sha256, "telegram", "1", "tg", AHORA)

    assert _filas(tmp_path, "SELECT usado_en FROM tokens WHERE sha256 = ?", segundo.sha256) == [
        (None,)
    ]
    resuelto = await store.resolver("telegram", "1")
    assert resuelto is not None and resuelto.usuario_id == "alberto"
    # El token sigue vigente y canjea en otra puerta.
    await store.canjear_atomico(segundo.sha256, "telegram", "2", "tg", AHORA)


async def test_canje_atomico_rollback(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _alta(store)
    generado, fila = _token()
    await store.emitir_token(fila)
    # Fuerza un fallo DESPUÉS de marcar el token usado: el INSERT del vínculo aborta.
    with sqlite3.connect(tmp_path / "identity.db") as conn:
        conn.execute(
            "CREATE TRIGGER falla_vinculo BEFORE INSERT ON vinculos "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
    with pytest.raises(sqlite3.Error):
        await store.canjear_atomico(generado.sha256, "telegram", "1", "tg", AHORA)

    assert _filas(tmp_path, "SELECT usado_en FROM tokens WHERE sha256 = ?", generado.sha256) == [
        (None,)
    ]
    assert _filas(tmp_path, "SELECT COUNT(*) FROM vinculos") == [(0,)]


async def test_canje_crea_vinculo_y_resuelve(store: SqliteIdentityStore) -> None:
    await store.crear_usuario(
        Usuario(
            id="ana",
            nombre="Ana",
            rol=Rol.GUEST,
            agentes=frozenset({"dev", "general"}),
            creado_en=AHORA,
        )
    )
    generado, fila = _token("ana")
    await store.emitir_token(fila)
    usuario, vinculo = await store.canjear_atomico(
        generado.sha256, "telegram", "42", "Ana en Telegram", AHORA
    )
    assert vinculo.canal == "telegram" and vinculo.reetiquetado_en is None
    assert usuario.agentes == frozenset({"dev", "general"})

    resuelto = await store.resolver("telegram", "42")
    assert resuelto is not None
    assert (resuelto.usuario_id, resuelto.nombre, resuelto.rol) == ("ana", "Ana", Rol.GUEST)
    assert resuelto.agentes == ("dev", "general")
    assert [v.id_externo for v in await store.listar_vinculos("ana")] == ["42"]

    await store.marcar_reetiquetado("telegram", "42", AHORA)
    assert (await store.listar_vinculos("ana"))[0].reetiquetado_en == AHORA


async def test_revocado_no_resuelve(store: SqliteIdentityStore) -> None:
    await _alta(store)
    generado, fila = _token()
    await store.emitir_token(fila)
    await store.canjear_atomico(generado.sha256, "telegram", "1", "tg", AHORA)
    assert await store.resolver("telegram", "1") is not None

    await store.revocar_usuario("alberto", AHORA)
    assert await store.resolver("telegram", "1") is None
    with pytest.raises(UsuarioNoEncontradoError):
        await store.revocar_usuario("nadie", AHORA)


async def test_token_de_usuario_revocado_no_canjea(store: SqliteIdentityStore) -> None:
    await _alta(store)
    generado, fila = _token()
    await store.emitir_token(fila)
    await store.revocar_usuario("alberto", AHORA)
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(generado.sha256, "telegram", "1", "tg", AHORA)


async def test_resolucion_sin_cache_entre_dos_conexiones(tmp_path: Path) -> None:
    daemon = _store(tmp_path)
    cli = _store(tmp_path)  # otra instancia, otra conexión: el CLI con el daemon andando
    await _alta(cli)
    generado, fila = _token()
    await cli.emitir_token(fila)
    await daemon.canjear_atomico(generado.sha256, "telegram", "1", "tg", AHORA)
    assert await daemon.resolver("telegram", "1") is not None

    await cli.revocar_usuario("alberto", AHORA)
    assert await daemon.resolver("telegram", "1") is None


async def test_solo_hash_en_disco(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _alta(store)
    generado, fila = _token()
    texto = generado.mostrar()
    await store.emitir_token(fila)
    await store.canjear_atomico(generado.sha256, "telegram", "1", "tg", AHORA)

    ficheros = [p for p in tmp_path.iterdir() if p.is_file()]
    assert ficheros
    for fichero in ficheros:
        crudo = fichero.read_bytes()
        assert texto.encode() not in crudo
        assert texto.replace("-", "").encode() not in crudo
    assert _filas(tmp_path, "SELECT sha256 FROM tokens") == [(generado.sha256,)]


async def test_pragmas_wal_y_busy_timeout(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _alta(store)
    assert _filas(tmp_path, "PRAGMA journal_mode") == [("wal",)]
    assert store.busy_timeout_ms > 0


async def test_canje_con_ahora_naive_se_toma_como_utc(store: SqliteIdentityStore) -> None:
    """``ahora`` naive se interpreta como UTC, igual que al persistir (no TypeError)."""
    await _alta(store, "ana", Rol.GUEST)
    generado, fila = _token("ana")
    await store.emitir_token(fila)

    usuario, _ = await store.canjear_atomico(
        generado.sha256, "telegram", "42", "Ana", AHORA.replace(tzinfo=None)
    )

    assert usuario.id == "ana"


# ── métodos de gestión (PR2-U2) ─────────────────────────────────────────────


async def _vincular(store: SqliteIdentityStore, usuario: str, canal: str, id_externo: str) -> None:
    _, fila = _token(usuario)
    await store.emitir_token(fila)
    await store.canjear_atomico(fila.sha256, canal, id_externo, "etiqueta", AHORA)


async def test_desvincular_borra_solo_esa_puerta(store: SqliteIdentityStore) -> None:
    await _alta(store)
    await _vincular(store, "alberto", "telegram", "1")
    await _vincular(store, "alberto", "gateway", "tel")

    assert await store.desvincular("telegram", "1") is True

    assert await store.resolver("telegram", "1") is None
    assert await store.resolver("gateway", "tel") is not None
    assert await store.desvincular("telegram", "1") is False


async def test_renombrar_cambiar_rol_y_fijar_agentes(store: SqliteIdentityStore) -> None:
    await _alta(store, rol=Rol.GUEST)

    await store.renombrar_usuario("alberto", "Beto")
    await store.cambiar_rol("alberto", Rol.OPERATOR)
    await store.fijar_agentes("alberto", frozenset({"b", "a"}))

    usuario = await store.obtener_usuario("alberto")
    assert usuario is not None
    assert (usuario.nombre, usuario.rol, usuario.agentes) == (
        "Beto",
        Rol.OPERATOR,
        frozenset({"a", "b"}),
    )
    await store.fijar_agentes("alberto", None)
    usuario = await store.obtener_usuario("alberto")
    assert usuario is not None and usuario.agentes is None


@pytest.mark.parametrize("operacion", ["renombrar", "rol", "agentes"])
async def test_modificar_usuario_inexistente_falla(
    store: SqliteIdentityStore, operacion: str
) -> None:
    with pytest.raises(UsuarioNoEncontradoError):
        if operacion == "renombrar":
            await store.renombrar_usuario("nadie", "X")
        elif operacion == "rol":
            await store.cambiar_rol("nadie", Rol.OPERATOR)
        else:
            await store.fijar_agentes("nadie", None)


async def test_contar_operadores_activos_excluye_revocados_e_invitados(
    store: SqliteIdentityStore,
) -> None:
    assert await store.contar_operadores_activos() == 0
    await _alta(store, "alberto", Rol.OPERATOR)
    await _alta(store, "maria", Rol.OPERATOR)
    await _alta(store, "pepe", Rol.GUEST)
    assert await store.contar_operadores_activos() == 2

    await store.revocar_usuario("maria", AHORA)

    assert await store.contar_operadores_activos() == 1


async def test_pendientes_de_reetiquetado_filtra_exacto(store: SqliteIdentityStore) -> None:
    await _alta(store, "alberto")
    await _alta(store, "maria")
    await _vincular(store, "alberto", "telegram", "1")
    await _vincular(store, "alberto", "telegram", "2")
    await _vincular(store, "maria", "telegram", "3")
    await store.marcar_reetiquetado("telegram", "2", AHORA)
    await store.revocar_usuario("maria", AHORA)

    pendientes = await store.listar_pendientes_reetiquetado()

    # "2" ya está hecho; "3" es de un usuario revocado (no se reetiqueta).
    assert [(v.canal, v.id_externo) for v in pendientes] == [("telegram", "1")]


async def test_identity_db_con_permisos_600(tmp_path: Path) -> None:
    """``identity.db`` guarda hashes de tokens de pocos bits: solo el dueño lo lee
    (misma convención 600 que las credenciales). Vale para el WAL también."""
    import stat

    ruta = tmp_path / "data" / "identity.db"
    store = _store(ruta.parent)
    await _alta(store)

    # El -wal/-shm solo existen mientras hay conexiones abiertas: se miran si están.
    ficheros = [ruta] + [
        f
        for f in (ruta.with_name("identity.db-wal"), ruta.with_name("identity.db-shm"))
        if f.exists()
    ]
    for fichero in ficheros:
        assert stat.S_IMODE(fichero.stat().st_mode) == 0o600, fichero


async def test_identity_db_existente_se_corrige_a_600(tmp_path: Path) -> None:
    """Una instalación previa con 0644 se corrige al abrir."""
    import stat

    ruta = tmp_path / "identity.db"
    ruta.touch(mode=0o644)
    ruta.chmod(0o644)

    await _alta(_store(tmp_path))

    assert stat.S_IMODE(ruta.stat().st_mode) == 0o600


_SCHEMA_ROLES_EN_ESPANOL = """
CREATE TABLE usuarios (
    id TEXT PRIMARY KEY, nombre TEXT NOT NULL,
    rol TEXT NOT NULL CHECK (rol IN ('operador', 'invitado')),
    agentes TEXT, creado_en TEXT NOT NULL, revocado_en TEXT
);
CREATE TABLE tokens (
    sha256 TEXT PRIMARY KEY, usuario_id TEXT NOT NULL REFERENCES usuarios(id),
    origen TEXT NOT NULL CHECK (origen IN ('invitacion', 'autoservicio')),
    creado_en TEXT NOT NULL, expira TEXT NOT NULL, usado_en TEXT, invalidado_en TEXT
);
CREATE TABLE vinculos (
    canal TEXT NOT NULL, id_externo TEXT NOT NULL,
    usuario_id TEXT NOT NULL REFERENCES usuarios(id),
    etiqueta TEXT NOT NULL DEFAULT '', creado_en TEXT NOT NULL, reetiquetado_en TEXT,
    PRIMARY KEY (canal, id_externo)
);
INSERT INTO usuarios VALUES ('ana', 'Ana', 'operador', NULL, '2026-01-01T00:00:00+00:00', NULL);
INSERT INTO usuarios VALUES ('bea', 'Bea', 'invitado', '["dev"]', '2026-01-01T00:00:00+00:00', NULL);
INSERT INTO vinculos VALUES ('telegram', '42', 'ana', '', '2026-01-01T00:00:00+00:00', NULL);
"""


async def test_migra_roles_en_espanol_a_operator_guest(tmp_path: Path) -> None:
    con = sqlite3.connect(tmp_path / "identity.db")
    con.executescript(_SCHEMA_ROLES_EN_ESPANOL)
    con.close()

    store = _store(tmp_path)
    ana, bea = await store.obtener_usuario("ana"), await store.obtener_usuario("bea")
    assert ana is not None and ana.rol is Rol.OPERATOR
    assert bea is not None and bea.rol is Rol.GUEST
    assert [v.usuario_id for v in await store.listar_vinculos("ana")] == ["ana"]
    # El CHECK nuevo acepta los valores en inglés y la migración es idempotente.
    await _alta(store, "carla", Rol.GUEST)
    carla = await _store(tmp_path).obtener_usuario("carla")
    assert carla is not None and carla.rol is Rol.GUEST
    con = sqlite3.connect(tmp_path / "identity.db")
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'tokens'").fetchone()[0]
    assert "REFERENCES usuarios(id)" in sql
    con.close()
