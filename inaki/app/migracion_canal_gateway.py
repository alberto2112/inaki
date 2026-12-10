"""Migración one-shot de los datos guardados del canal ``android`` al nombre ``gateway``.

El canal se llamaba ``android`` aunque su API sirve a cualquier app cliente (2026-12,
nota ``canal-gateway`` en ``docs/migraciones.md``). El nombre del canal no vive solo en
la config: es un VALOR guardado en varias bases y un segmento de varias rutas. Esta
migración los reescribe al arrancar el daemon, ANTES de que se abra ningún store:

- ``identity.db``: ``vinculos.canal`` (sin esto, un dispositivo emparejado deja de
  autenticar).
- ``history.db`` de cada agente: ``history``, ``agent_state``, ``conversation_identity``
  (``channel`` e ``identity_channel``) y ``message_face_metadata``.
- La DB de memoria de cada agente: ``memories.channel``.
- ``background_tasks.db``: ``bg_tasks.channel``.
- ``scheduler.db``: el destino ``android:<x>`` de ``trigger_payload`` (JSON).
- Ficheros: ``data/android.db`` → ``data/gateway.db`` y ``data/android_tls/`` →
  ``data/gateway_tls/`` (mismo certificado: el pin de la app no cambia), solo si la
  config no fija otra ruta; ``<workspace>/android/`` → ``<workspace>/gateway/`` (y las
  rutas que lo nombran en ``ficheros.ruta``, el historial, la memoria y las tareas);
  ``<home>/users/android/`` → ``users/gateway/``; y los digests del canal.

Idempotente: lo que ya se llama ``gateway`` no se toca, y una segunda pasada no cambia
nada ni loguea. Nunca pisa un destino con contenido: lo avisa y deja el origen donde
está. Cada base se reescribe en una transacción: o cambia entera o no cambia.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from inaki.channels.gateway.config import NOMBRE_VIEJO, GatewayListenerConfig
from inaki.config import AgentConfig, GlobalConfig
from inaki.kernel.domain.agent_settings import sanitize_digest_scope

logger = logging.getLogger(__name__)

NOMBRE_NUEVO = "gateway"

# (tabla, columna) que guardan el nombre del canal, por base.
_COLUMNAS_HISTORIAL = (
    ("history", "channel"),
    ("agent_state", "channel"),
    ("conversation_identity", "channel"),
    ("conversation_identity", "identity_channel"),
    ("message_face_metadata", "channel"),
)
# (tabla, columna) de texto libre que puede citar una ruta del workspace del canal.
_TEXTO_CON_RUTAS_HISTORIAL = (("history", "content"), ("history", "full_content"))
_TEXTO_CON_RUTAS_MEMORIA = (("memories", "content"),)
_TEXTO_CON_RUTAS_BG = (("bg_tasks", "prompt"), ("bg_tasks", "input_files"))
_CLAVES_DE_DESTINO = ("target", "output_channel")


class _Resumen:
    """Cuenta lo cambiado para loguear UNA línea al final (nada si no cambió nada)."""

    def __init__(self) -> None:
        self.cambios: list[str] = []

    def filas(self, donde: str, n: int) -> None:
        if n:
            self.cambios.append(f"{donde}: {n}")

    def movido(self, origen: Path, destino: Path) -> None:
        self.cambios.append(f"{origen} → {destino}")


def migrar_canal_android_a_gateway(
    global_config: GlobalConfig, agentes: Iterable[AgentConfig], home: Path
) -> None:
    """Reescribe ``android`` → ``gateway`` en los datos de la instancia (ver el módulo)."""
    agentes = list(agentes)
    resumen = _Resumen()

    _migrar_listener(global_config, resumen)

    workspaces = _workspaces(agentes)
    for ws in workspaces:
        _mover(ws / NOMBRE_VIEJO, ws / NOMBRE_NUEVO, resumen)
    # Solo se reescriben rutas de los workspaces cuyo directorio viejo ya no existe: si
    # el movimiento no pudo hacerse, las rutas viejas siguen siendo las correctas.
    prefijos = _prefijos_de_ruta(agentes)

    _mover(home / "users" / NOMBRE_VIEJO, home / "users" / NOMBRE_NUEVO, resumen)
    _migrar_digests(agentes, resumen)

    _relabel(
        Path(global_config.identity.db_filename), (("vinculos", "canal"),), (), prefijos, resumen
    )
    for db in _unicas(Path(a.chat_history.db_filename) for a in agentes):
        _relabel(db, _COLUMNAS_HISTORIAL, _TEXTO_CON_RUTAS_HISTORIAL, prefijos, resumen)
    for db in _unicas(Path(a.memories.db_filename) for a in agentes):
        _relabel(db, (("memories", "channel"),), _TEXTO_CON_RUTAS_MEMORIA, prefijos, resumen)
    for directorio in _unicas(Path(a.chat_history.db_filename).parent for a in agentes):
        _relabel(
            directorio / "background_tasks.db",
            (("bg_tasks", "channel"),),
            _TEXTO_CON_RUTAS_BG,
            prefijos,
            resumen,
        )
    _migrar_scheduler(Path(global_config.scheduler.db_filename), prefijos, resumen)
    _migrar_ficheros(_listener(global_config), prefijos, resumen)

    if resumen.cambios:
        logger.info("Migración canal android → gateway aplicada (%s).", "; ".join(resumen.cambios))


# ---------------------------------------------------------------------------
# Ficheros y carpetas
# ---------------------------------------------------------------------------


def _listener(global_config: GlobalConfig) -> GatewayListenerConfig:
    return global_config.listener(NOMBRE_NUEVO, GatewayListenerConfig) or GatewayListenerConfig()


def _migrar_listener(global_config: GlobalConfig, resumen: _Resumen) -> None:
    """Mueve la DB y el certificado del default viejo al nuevo, si la config no los fija."""
    listener = _listener(global_config)
    defaults = GatewayListenerConfig()
    if listener.db_filename == defaults.db_filename:
        nuevo = Path(defaults.db_filename)
        viejo = nuevo.with_name(f"{NOMBRE_VIEJO}.db")
        # La DB va con su WAL: sin él se perderían las últimas escrituras confirmadas.
        if _mover(viejo, nuevo, resumen):
            for sufijo in ("-wal", "-shm"):
                _mover(Path(f"{viejo}{sufijo}"), Path(f"{nuevo}{sufijo}"), resumen)
    if listener.tls_dir == defaults.tls_dir:
        nuevo = Path(defaults.tls_dir)
        _mover(nuevo.with_name(f"{NOMBRE_VIEJO}_tls"), nuevo, resumen)


def _mover(origen: Path, destino: Path, resumen: _Resumen) -> bool:
    """Renombra ``origen`` a ``destino``. Un destino que es una carpeta vacía se reemplaza;
    uno con contenido no se pisa: se avisa y el origen queda donde está."""
    if not origen.exists():
        return False
    if destino.exists():
        if destino.is_dir() and not destino.is_symlink() and not any(destino.iterdir()):
            destino.rmdir()
        else:
            logger.warning(
                "Migración canal android → gateway: no se mueve %s porque %s ya existe. "
                "Juntalos a mano y reiniciá.",
                origen,
                destino,
            )
            return False
    try:
        origen.rename(destino)
    except OSError as exc:
        logger.error(
            "Migración canal android → gateway: no se pudo mover %s a %s (%s)",
            origen,
            destino,
            exc,
        )
        return False
    resumen.movido(origen, destino)
    return True


def _workspaces(agentes: list[AgentConfig]) -> list[Path]:
    return _unicas(Path(a.workspace.path).expanduser().resolve() for a in agentes)


def _prefijos_de_ruta(agentes: list[AgentConfig]) -> list[tuple[str, str]]:
    """``(viejo, nuevo)`` de cada workspace movido, como prefijo de ruta con su ``/``.

    Va con las dos grafías del workspace (la de la config y la resuelta): si la config
    lo nombra por un symlink, lo guardado puede usar cualquiera de las dos."""
    grafias: list[Path] = []
    for agente in agentes:
        escrito = Path(agente.workspace.path).expanduser()
        resuelto = escrito.resolve()
        # Si el directorio viejo sigue ahí, no se movió: sus rutas siguen valiendo.
        if not (resuelto / NOMBRE_VIEJO).exists():
            grafias.extend((escrito, resuelto))
    return [(f"{ws / NOMBRE_VIEJO}/", f"{ws / NOMBRE_NUEVO}/") for ws in _unicas(grafias)]


def _migrar_digests(agentes: list[AgentConfig], resumen: _Resumen) -> None:
    """Renombra los digests del canal. Los ``chat_id`` salen de las bases (antes de
    reescribirlas): adivinarlos del nombre del fichero es ambiguo (``_`` separa y
    también puede estar dentro de un id)."""
    for agente in agentes:
        plantilla = agente.memories.digest_filename
        aid = sanitize_digest_scope(agente.id)
        chats = _chats_del_canal(Path(agente.chat_history.db_filename), agente.id)
        chats |= _chats_del_canal(Path(agente.memories.db_filename), agente.id, "memories")
        for chat in sorted(chats):
            cid = sanitize_digest_scope(chat)
            viejo = Path(plantilla.format(agent_id=aid, channel=NOMBRE_VIEJO, chat_id=cid))
            nuevo = Path(plantilla.format(agent_id=aid, channel=NOMBRE_NUEVO, chat_id=cid))
            _mover(viejo, nuevo, resumen)


def _chats_del_canal(db: Path, agent_id: str, tabla: str = "history") -> set[str]:
    try:
        with _abrir(db) as con:
            if con is None or not _tiene_columna(con, tabla, "channel"):
                return set()
            filas = con.execute(
                f"SELECT DISTINCT chat_id FROM {tabla} WHERE channel = ? AND agent_id = ?",
                (NOMBRE_VIEJO, agent_id),
            ).fetchall()
    except sqlite3.Error as exc:
        _base_sin_migrar(db, exc)
        return set()
    return {fila[0] for fila in filas if fila[0] is not None}


# ---------------------------------------------------------------------------
# Bases
# ---------------------------------------------------------------------------


@contextmanager
def _abrir(db: Path) -> Iterator[sqlite3.Connection | None]:
    """Conexión a una base QUE YA EXISTE (``None`` si no): la migración no crea bases."""
    if str(db) == ":memory:" or not db.is_file():
        yield None
        return
    con = sqlite3.connect(f"file:{db}?mode=rw", uri=True)
    try:
        yield con
    finally:
        con.close()


def _tiene_columna(con: sqlite3.Connection, tabla: str, columna: str) -> bool:
    return any(fila[1] == columna for fila in con.execute(f"PRAGMA table_info({tabla})"))


def _relabel(
    db: Path,
    columnas: tuple[tuple[str, str], ...],
    texto: tuple[tuple[str, str], ...],
    prefijos: list[tuple[str, str]],
    resumen: _Resumen,
) -> None:
    """``android`` → ``gateway`` en ``columnas`` y los prefijos de ruta en ``texto``,
    en UNA transacción.

    Una fila cuya clave ya existe con ``gateway`` (``OR IGNORE``) queda con ``android``:
    no se borra nada guardado. Se avisa, y el resto de la base se migra igual."""
    cambios: list[tuple[str, int]] = []
    restos: list[tuple[str, int]] = []
    try:
        with _abrir(db) as con:
            if con is None:
                return
            with con:
                for tabla, columna in columnas:
                    if not _tiene_columna(con, tabla, columna):
                        continue
                    n = con.execute(
                        f"UPDATE OR IGNORE {tabla} SET {columna} = ? WHERE {columna} = ?",
                        (NOMBRE_NUEVO, NOMBRE_VIEJO),
                    ).rowcount
                    cambios.append((f"{db.name} {tabla}.{columna}", n))
                    quedan = con.execute(
                        f"SELECT COUNT(*) FROM {tabla} WHERE {columna} = ?", (NOMBRE_VIEJO,)
                    ).fetchone()[0]
                    if quedan:
                        restos.append((f"{tabla}.{columna}", quedan))
                for tabla, columna in texto:
                    if not _tiene_columna(con, tabla, columna):
                        continue
                    for viejo, nuevo in prefijos:
                        n = con.execute(
                            f"UPDATE {tabla} SET {columna} = REPLACE({columna}, ?, ?) "
                            f"WHERE instr({columna}, ?) > 0",
                            (viejo, nuevo, viejo),
                        ).rowcount
                        cambios.append((f"{db.name} rutas en {tabla}.{columna}", n))
    except sqlite3.Error as exc:
        _base_sin_migrar(db, exc)
        return
    for donde, n in cambios:
        resumen.filas(donde, n)
    for donde, n in restos:
        logger.warning(
            "Migración canal android → gateway: en %s, %d fila(s) de %s siguen con "
            "'android' porque ya existía la misma clave con 'gateway' (se conserva la "
            "nueva; la vieja no se borra).",
            db,
            n,
            donde,
        )


def _base_sin_migrar(db: Path, exc: sqlite3.Error) -> None:
    logger.error(
        "Migración canal android → gateway: %s quedó sin migrar (%s). El arranque sigue, "
        "pero lo guardado como 'android' en esa base no se ve como 'gateway'; se reintenta "
        "en el próximo arranque.",
        db,
        exc,
    )


def _migrar_scheduler(db: Path, prefijos: list[tuple[str, str]], resumen: _Resumen) -> None:
    """Destinos ``android:<x>`` (y rutas del workspace) dentro de ``trigger_payload``."""
    n = 0
    try:
        with _abrir(db) as con:
            if con is None or not _tiene_columna(con, "scheduled_tasks", "trigger_payload"):
                return
            with con:
                filas = con.execute(
                    "SELECT id, trigger_payload FROM scheduled_tasks "
                    "WHERE instr(trigger_payload, ?) > 0",
                    (NOMBRE_VIEJO,),
                ).fetchall()
                for task_id, crudo in filas:
                    try:
                        payload = json.loads(crudo)
                    except (TypeError, ValueError):
                        continue
                    nuevo = _migrar_valor(payload, None, prefijos)
                    if nuevo != payload:
                        con.execute(
                            "UPDATE scheduled_tasks SET trigger_payload = ? WHERE id = ?",
                            (json.dumps(nuevo, ensure_ascii=False), task_id),
                        )
                        n += 1
    except sqlite3.Error as exc:
        _base_sin_migrar(db, exc)
        return
    resumen.filas(f"{db.name} scheduled_tasks.trigger_payload", n)


def _migrar_valor(valor: Any, clave: str | None, prefijos: list[tuple[str, str]]) -> Any:
    if isinstance(valor, dict):
        return {k: _migrar_valor(v, k, prefijos) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_migrar_valor(v, None, prefijos) for v in valor]
    if not isinstance(valor, str):
        return valor
    if clave in _CLAVES_DE_DESTINO and valor.startswith(f"{NOMBRE_VIEJO}:"):
        valor = f"{NOMBRE_NUEVO}:{valor[len(NOMBRE_VIEJO) + 1 :]}"
    for viejo, nuevo in prefijos:
        valor = valor.replace(viejo, nuevo)
    return valor


def _migrar_ficheros(
    listener: GatewayListenerConfig, prefijos: list[tuple[str, str]], resumen: _Resumen
) -> None:
    """``ficheros.ruta`` de la base del gateway (ya en su ruta final)."""
    _relabel(Path(listener.db_filename), (), (("ficheros", "ruta"),), prefijos, resumen)


def _unicas(rutas: Iterable[Path]) -> list[Path]:
    vistas: dict[str, Path] = {}
    for ruta in rutas:
        vistas.setdefault(str(ruta), ruta)
    return list(vistas.values())
