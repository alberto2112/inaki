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

from inaki.channels.gateway.config import OLD_NAME, GatewayListenerConfig
from inaki.config import AgentConfig, GlobalConfig
from inaki.kernel.domain.agent_settings import sanitize_digest_scope

logger = logging.getLogger(__name__)

NEW_NAME = "gateway"

# (tabla, columna) que guardan el nombre del canal, por base.
_HISTORY_COLUMNS = (
    ("history", "channel"),
    ("agent_state", "channel"),
    ("conversation_identity", "channel"),
    ("conversation_identity", "identity_channel"),
    ("message_face_metadata", "channel"),
)
# (tabla, columna) de texto libre que puede citar una ruta del workspace del canal.
_TEXT_WITH_HISTORY_PATHS = (("history", "content"), ("history", "full_content"))
_TEXT_WITH_MEMORY_PATHS = (("memories", "content"),)
_TEXT_WITH_BG_PATHS = (("bg_tasks", "prompt"), ("bg_tasks", "input_files"))
_TARGET_KEYS = ("target", "output_channel")


class _Summary:
    """Cuenta lo cambiado para loguear UNA línea al final (nada si no cambió nada)."""

    def __init__(self) -> None:
        self.changes: list[str] = []

    def rows(self, where: str, n: int) -> None:
        if n:
            self.changes.append(f"{where}: {n}")

    def moved(self, source: Path, target: Path) -> None:
        self.changes.append(f"{source} → {target}")


def migrate_android_channel_to_gateway(
    global_config: GlobalConfig, agents: Iterable[AgentConfig], home: Path
) -> None:
    """Reescribe ``android`` → ``gateway`` en los datos de la instancia (ver el módulo)."""
    agents = list(agents)
    summary = _Summary()

    _migrate_listener(global_config, summary)

    workspaces = _workspaces(agents)
    for ws in workspaces:
        _mover(ws / OLD_NAME, ws / NEW_NAME, summary)
    # Solo se reescriben rutas de los workspaces cuyo directorio viejo ya no existe: si
    # el movimiento no pudo hacerse, las rutas viejas siguen siendo las correctas.
    prefixes = _path_prefixes(agents)

    _mover(home / "users" / OLD_NAME, home / "users" / NEW_NAME, summary)
    _migrate_digests(agents, summary)

    _relabel(
        Path(global_config.identity.db_filename), (("vinculos", "canal"),), (), prefixes, summary
    )
    for db in _unique(Path(a.chat_history.db_filename) for a in agents):
        _relabel(db, _HISTORY_COLUMNS, _TEXT_WITH_HISTORY_PATHS, prefixes, summary)
    for db in _unique(Path(a.memories.db_filename) for a in agents):
        _relabel(db, (("memories", "channel"),), _TEXT_WITH_MEMORY_PATHS, prefixes, summary)
    for directory in _unique(Path(a.chat_history.db_filename).parent for a in agents):
        _relabel(
            directory / "background_tasks.db",
            (("bg_tasks", "channel"),),
            _TEXT_WITH_BG_PATHS,
            prefixes,
            summary,
        )
    _migrate_scheduler(Path(global_config.scheduler.db_filename), prefixes, summary)
    _migrate_files(_listener(global_config), prefixes, summary)

    if summary.changes:
        logger.info("Migración canal android → gateway aplicada (%s).", "; ".join(summary.changes))


# ---------------------------------------------------------------------------
# Ficheros y carpetas
# ---------------------------------------------------------------------------


def _listener(global_config: GlobalConfig) -> GatewayListenerConfig:
    return global_config.listener(NEW_NAME, GatewayListenerConfig) or GatewayListenerConfig()


def _migrate_listener(global_config: GlobalConfig, summary: _Summary) -> None:
    """Mueve la DB y el certificado del default viejo al nuevo, si la config no los fija."""
    listener = _listener(global_config)
    defaults = GatewayListenerConfig()
    if listener.db_filename == defaults.db_filename:
        new_value = Path(defaults.db_filename)
        old = new_value.with_name(f"{OLD_NAME}.db")
        # La DB va con su WAL: sin él se perderían las últimas escrituras confirmadas.
        if _mover(old, new_value, summary):
            for suffix in ("-wal", "-shm"):
                _mover(Path(f"{old}{suffix}"), Path(f"{new_value}{suffix}"), summary)
    if listener.tls_dir == defaults.tls_dir:
        new_value = Path(defaults.tls_dir)
        _mover(new_value.with_name(f"{OLD_NAME}_tls"), new_value, summary)


def _mover(source: Path, target: Path, summary: _Summary) -> bool:
    """Renombra ``origen`` a ``destino``. Un destino que es una carpeta vacía se reemplaza;
    uno con contenido no se pisa: se avisa y el origen queda donde está."""
    if not source.exists():
        return False
    if target.exists():
        if target.is_dir() and not target.is_symlink() and not any(target.iterdir()):
            target.rmdir()
        else:
            logger.warning(
                "Migración canal android → gateway: no se mueve %s porque %s ya existe. "
                "Juntalos a mano y reiniciá.",
                source,
                target,
            )
            return False
    try:
        source.rename(target)
    except OSError as exc:
        logger.error(
            "Migración canal android → gateway: no se pudo mover %s a %s (%s)",
            source,
            target,
            exc,
        )
        return False
    summary.moved(source, target)
    return True


def _workspaces(agents: list[AgentConfig]) -> list[Path]:
    return _unique(Path(a.workspace.path).expanduser().resolve() for a in agents)


def _path_prefixes(agents: list[AgentConfig]) -> list[tuple[str, str]]:
    """``(viejo, nuevo)`` de cada workspace movido, como prefijo de ruta con su ``/``.

    Va con las dos grafías del workspace (la de la config y la resuelta): si la config
    lo nombra por un symlink, lo guardado puede usar cualquiera de las dos."""
    spellings: list[Path] = []
    for agent in agents:
        written = Path(agent.workspace.path).expanduser()
        resolved_value = written.resolve()
        # Si el directorio viejo sigue ahí, no se movió: sus rutas siguen valiendo.
        if not (resolved_value / OLD_NAME).exists():
            spellings.extend((written, resolved_value))
    return [(f"{ws / OLD_NAME}/", f"{ws / NEW_NAME}/") for ws in _unique(spellings)]


def _migrate_digests(agents: list[AgentConfig], summary: _Summary) -> None:
    """Renombra los digests del canal. Los ``chat_id`` salen de las bases (antes de
    reescribirlas): adivinarlos del nombre del fichero es ambiguo (``_`` separa y
    también puede estar dentro de un id)."""
    for agent in agents:
        template = agent.memories.digest_filename
        aid = sanitize_digest_scope(agent.id)
        chats = _channel_chats(Path(agent.chat_history.db_filename), agent.id)
        chats |= _channel_chats(Path(agent.memories.db_filename), agent.id, "memories")
        for chat in sorted(chats):
            cid = sanitize_digest_scope(chat)
            old = Path(template.format(agent_id=aid, channel=OLD_NAME, chat_id=cid))
            new_value = Path(template.format(agent_id=aid, channel=NEW_NAME, chat_id=cid))
            _mover(old, new_value, summary)


def _channel_chats(db: Path, agent_id: str, table: str = "history") -> set[str]:
    try:
        with _open_db(db) as with_:
            if with_ is None or not _has_column(with_, table, "channel"):
                return set()
            rows = with_.execute(
                f"SELECT DISTINCT chat_id FROM {table} WHERE channel = ? AND agent_id = ?",
                (OLD_NAME, agent_id),
            ).fetchall()
    except sqlite3.Error as exc:
        _unmigrated_base(db, exc)
        return set()
    return {row[0] for row in rows if row[0] is not None}


# ---------------------------------------------------------------------------
# Bases
# ---------------------------------------------------------------------------


@contextmanager
def _open_db(db: Path) -> Iterator[sqlite3.Connection | None]:
    """Conexión a una base QUE YA EXISTE (``None`` si no): la migración no crea bases."""
    if str(db) == ":memory:" or not db.is_file():
        yield None
        return
    with_ = sqlite3.connect(f"file:{db}?mode=rw", uri=True)
    try:
        yield with_
    finally:
        with_.close()


def _has_column(with_: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in with_.execute(f"PRAGMA table_info({table})"))


def _relabel(
    db: Path,
    columns: tuple[tuple[str, str], ...],
    text: tuple[tuple[str, str], ...],
    prefixes: list[tuple[str, str]],
    summary: _Summary,
) -> None:
    """``android`` → ``gateway`` en ``columnas`` y los prefijos de ruta en ``texto``,
    en UNA transacción.

    Una fila cuya clave ya existe con ``gateway`` (``OR IGNORE``) queda con ``android``:
    no se borra nada guardado. Se avisa, y el resto de la base se migra igual."""
    changes: list[tuple[str, int]] = []
    leftovers: list[tuple[str, int]] = []
    try:
        with _open_db(db) as with_:
            if with_ is None:
                return
            with with_:
                for table, column in columns:
                    if not _has_column(with_, table, column):
                        continue
                    n = with_.execute(
                        f"UPDATE OR IGNORE {table} SET {column} = ? WHERE {column} = ?",
                        (NEW_NAME, OLD_NAME),
                    ).rowcount
                    changes.append((f"{db.name} {table}.{column}", n))
                    remaining = with_.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (OLD_NAME,)
                    ).fetchone()[0]
                    if remaining:
                        leftovers.append((f"{table}.{column}", remaining))
                for table, column in text:
                    if not _has_column(with_, table, column):
                        continue
                    for old, new_value in prefixes:
                        n = with_.execute(
                            f"UPDATE {table} SET {column} = REPLACE({column}, ?, ?) "
                            f"WHERE instr({column}, ?) > 0",
                            (old, new_value, old),
                        ).rowcount
                        changes.append((f"{db.name} rutas en {table}.{column}", n))
    except sqlite3.Error as exc:
        _unmigrated_base(db, exc)
        return
    for where, n in changes:
        summary.rows(where, n)
    for where, n in leftovers:
        logger.warning(
            "Migración canal android → gateway: en %s, %d fila(s) de %s siguen con "
            "'android' porque ya existía la misma clave con 'gateway' (se conserva la "
            "nueva; la vieja no se borra).",
            db,
            n,
            where,
        )


def _unmigrated_base(db: Path, exc: sqlite3.Error) -> None:
    logger.error(
        "Migración canal android → gateway: %s quedó sin migrar (%s). El arranque sigue, "
        "pero lo guardado como 'android' en esa base no se ve como 'gateway'; se reintenta "
        "en el próximo arranque.",
        db,
        exc,
    )


def _migrate_scheduler(db: Path, prefixes: list[tuple[str, str]], summary: _Summary) -> None:
    """Destinos ``android:<x>`` (y rutas del workspace) dentro de ``trigger_payload``."""
    n = 0
    try:
        with _open_db(db) as with_:
            if with_ is None or not _has_column(with_, "scheduled_tasks", "trigger_payload"):
                return
            with with_:
                rows = with_.execute(
                    "SELECT id, trigger_payload FROM scheduled_tasks "
                    "WHERE instr(trigger_payload, ?) > 0",
                    (OLD_NAME,),
                ).fetchall()
                for task_id, raw in rows:
                    try:
                        payload = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    new_value = _migrate_value(payload, None, prefixes)
                    if new_value != payload:
                        with_.execute(
                            "UPDATE scheduled_tasks SET trigger_payload = ? WHERE id = ?",
                            (json.dumps(new_value, ensure_ascii=False), task_id),
                        )
                        n += 1
    except sqlite3.Error as exc:
        _unmigrated_base(db, exc)
        return
    summary.rows(f"{db.name} scheduled_tasks.trigger_payload", n)


def _migrate_value(value: Any, key: str | None, prefixes: list[tuple[str, str]]) -> Any:
    if isinstance(value, dict):
        return {k: _migrate_value(v, k, prefixes) for k, v in value.items()}
    if isinstance(value, list):
        return [_migrate_value(v, None, prefixes) for v in value]
    if not isinstance(value, str):
        return value
    if key in _TARGET_KEYS and value.startswith(f"{OLD_NAME}:"):
        value = f"{NEW_NAME}:{value[len(OLD_NAME) + 1 :]}"
    for old, new_value in prefixes:
        value = value.replace(old, new_value)
    return value


def _migrate_files(
    listener: GatewayListenerConfig, prefixes: list[tuple[str, str]], summary: _Summary
) -> None:
    """``ficheros.ruta`` de la base del gateway (ya en su ruta final)."""
    _relabel(Path(listener.db_filename), (), (("ficheros", "ruta"),), prefixes, summary)


def _unique(paths: Iterable[Path]) -> list[Path]:
    views: dict[str, Path] = {}
    for path in paths:
        views.setdefault(str(path), path)
    return list(views.values())
