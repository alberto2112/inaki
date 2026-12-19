"""Ficheros del canal gateway: la tabla ``ficheros`` de ``gateway.db`` y su almacén en disco.

Cada adjunto (subido por la app o enviado por el agente) vive UNA vez en disco, en
``<workspace>/gateway/<sha256>.<ext>``, y tiene una fila por (usuario, sesión) con un
``file_id`` aleatorio: es el único identificador que sale al cliente, y el que autoriza la
descarga (``GET /v1/files/{file_id}``). El nombre que declara el cliente es solo una
etiqueta para mostrar: NUNCA decide la ruta en disco.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import aiosqlite
from PIL import Image

from inaki.channels.gateway.thumbnails import remove_thumbnails
from inaki.shared.artifact import ARTIFACT_EXTENSION, ARTIFACT_MIME

logger = logging.getLogger(__name__)

MAX_NAME = 120
"""Caracteres máximos del nombre que se guarda y se muestra."""
DEFAULT_NAME = "fichero"
DEFAULT_MIME = "application/octet-stream"
_CHUNK = 1024 * 1024

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS ficheros (
        file_id    TEXT PRIMARY KEY,
        usuario_id TEXT NOT NULL,
        session_id TEXT,
        agent_id   TEXT NOT NULL,
        ruta       TEXT NOT NULL,
        nombre     TEXT NOT NULL,
        mime       TEXT NOT NULL,
        sha256     TEXT NOT NULL,
        tamano     INTEGER NOT NULL,
        creado     TEXT NOT NULL,
        mensaje_id INTEGER,
        ancho      INTEGER,
        alto       INTEGER,
        origen     TEXT,
        voz        INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_ficheros_sesion ON ficheros(usuario_id, session_id)",
    # La biblioteca (``GET /v1/files``) recorre las filas del usuario de la más nueva a la más vieja.
    "CREATE INDEX IF NOT EXISTS ix_ficheros_usuario_creado ON ficheros(usuario_id, creado)",
)

THUMBS_DIRNAME = "gateway_thumbs"
"""Subdirectorio (junto a ``gateway.db``) de la caché de miniaturas; ver ``thumbnails``."""

ORIGIN_USER = "usuario"
ORIGIN_AGENT = "agente"
"""Quién envió un fichero (valores persistidos en ``ficheros.origen``; no se renombran)."""

_ADDED_COLUMNS = (("origen", "TEXT"), ("voz", "INTEGER"))
"""Columnas posteriores al esquema original, todas nullable: ``ensure_schema`` las agrega a una
``gateway.db`` que no las trae (las filas existentes se conservan con ``NULL``)."""

_VALID_MIME = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$"
)
_VALID_EXT = re.compile(r"^[a-z0-9]{1,10}$")

_OWN_MIMES: dict[str, str] = {ARTIFACT_EXTENSION: ARTIFACT_MIME}
"""Formatos propios que ``mimetypes`` no conoce, por extensión (en minúsculas, con punto).
Es el ÚNICO registro: ``safe_mime`` lo consulta antes que ``mimetypes``, sin tocar su tabla
global (que comparte todo el proceso)."""


def _guess_mime(name: str) -> str | None:
    return _OWN_MIMES.get(Path(name).suffix.lower()) or mimetypes.guess_type(name)[0]


def safe_name(name: str | None) -> str:
    """El nombre de un fichero para mostrar: sin rutas, sin control ni comillas, acotado.

    Quita todo lo que precede a la última barra (``/`` o ``\\``), los caracteres no
    imprimibles y las comillas (rompen ``Content-Disposition``), y los puntos iniciales
    (``..`` no es un nombre). Sin nada utilizable devuelve ``fichero``.
    """
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(c for c in base if c.isprintable() and c != '"').strip().lstrip(".").strip()
    return base[:MAX_NAME] or DEFAULT_NAME


def safe_mime(declared: str | None, name: str) -> str:
    """El mime declarado si tiene forma de mime; si no, el que sugiere el nombre."""
    if declared:
        candidate = declared.split(";", 1)[0].strip().lower()
        if _VALID_MIME.match(candidate):
            return candidate
    return _guess_mime(name) or DEFAULT_MIME


def _extension(name: str, mime: str) -> str:
    """La extensión del fichero en disco: la del nombre si es alfanumérica, si no la del mime."""
    suffix = Path(name).suffix.lstrip(".").lower()
    if _VALID_EXT.match(suffix):
        return suffix
    guessed = (mimetypes.guess_extension(mime) or "").lstrip(".").lower()
    return guessed if _VALID_EXT.match(guessed) else "bin"


def attachment_type(mime: str) -> str:
    """El tipo de la gramática de attachments para un mime: ``photo``/``audio``/``video``/``file``."""
    principal = mime.split("/", 1)[0]
    if principal == "image":
        return "photo"
    if principal in ("audio", "video"):
        return principal
    return "file"


_EXIF_ORIENTATION = 0x0112
_TRANSPOSED = frozenset({5, 6, 7, 8})
"""Orientaciones EXIF que giran la imagen 90°: el ancho y el alto se intercambian."""


def image_dimensions(path: Path, mime: str) -> tuple[int, int] | None:
    """``(ancho, alto)`` en píxeles de una imagen, tras la orientación EXIF; ``None`` si no se sabe.

    Solo para ``image/*``. Lee la cabecera (no decodifica los píxeles) y aplica la etiqueta de
    orientación a mano, que da lo mismo que ``ImageOps.exif_transpose`` sin pagar la
    transposición entera. Un formato que Pillow no abre (SVG), un fichero corrupto o una bomba
    de descompresión dan ``None``: la metadata es una cortesía para la app, nunca debe romper
    la entrega.
    """
    if not mime.startswith("image/"):
        return None
    try:
        with Image.open(path) as image:
            width, height = image.size
            orientation = image.getexif().get(_EXIF_ORIENTATION)
    except Exception:  # noqa: BLE001 — Pillow lanza de todo según el formato roto
        return None
    if width <= 0 or height <= 0:
        return None
    if orientation in _TRANSPOSED:
        width, height = height, width
    return width, height


FileKind = Literal["image", "video", "audio", "document"]
"""Tipo de un fichero para filtrar la biblioteca: sale del mime (``image/*``, ``video/*``,
``audio/*``; todo lo demás es ``document``)."""


def _fold(text: str | None) -> str:
    """Plegado de mayúsculas para buscar por nombre (Unicode, no solo ASCII)."""
    return (text or "").casefold()


@dataclass(frozen=True)
class File:
    file_id: str
    user_id: str
    session_id: str | None
    agent_id: str
    path: str
    name: str
    mime: str
    sha256: str
    size: int
    created: datetime
    message_id: int | None = None
    """Fila de ``history.db`` del mensaje que lo trae; ``None`` si todavía (o ya) no se sabe."""
    width: int | None = None
    height: int | None = None
    """Píxeles tras la orientación EXIF (solo imágenes que Pillow abre); ``None`` si no se sabe.
    No hay duración de audio/vídeo: ningún decodificador es dependencia declarada."""
    origin: str | None = None
    """``usuario`` | ``agente``: quién lo envió. ``None`` = no se sabe (fila anterior a la columna
    cuyo mensaje no se pudo resolver); sale del JSON solo cuando se conoce."""
    voice: bool | None = None
    """``True`` si llegó como nota de voz (la parte ``voz``), ``False`` si no. ``None`` = fila
    anterior a la columna: se infiere con :func:`is_voice_note`."""

    def a_json(self) -> dict[str, object]:
        """Lo que la app necesita para listar y bajar el adjunto.

        ``ancho``/``alto`` solo salen cuando se conocen (imágenes); ausentes, la app no puede
        reservar el hueco antes de bajar el fichero.
        """
        data: dict[str, object] = {
            "file_id": self.file_id,
            "nombre": self.name,
            "mime": self.mime,
            "tamano": self.size,
        }
        if self.width is not None and self.height is not None:
            data["ancho"] = self.width
            data["alto"] = self.height
        if self.origin is not None:
            data["origen"] = self.origin
        return data


def _row(f: Any) -> File:
    return File(
        file_id=str(f[0]),
        user_id=str(f[1]),
        session_id=str(f[2]) if f[2] is not None else None,
        agent_id=str(f[3]),
        path=str(f[4]),
        name=str(f[5]),
        mime=str(f[6]),
        sha256=str(f[7]),
        size=int(f[8]),
        created=datetime.fromisoformat(str(f[9])),
        message_id=int(f[10]) if f[10] is not None else None,
        width=int(f[11]) if f[11] is not None else None,
        height=int(f[12]) if f[12] is not None else None,
        origin=str(f[13]) if f[13] is not None else None,
        voice=bool(f[14]) if f[14] is not None else None,
    )


_COLUMNS = (
    "file_id, usuario_id, session_id, agent_id, ruta, nombre, mime, sha256, tamano, creado, "
    "mensaje_id, ancho, alto, origen, voz"
)
_ROWID = 15
"""Índice del ``rowid`` que ``list_page`` agrega detrás de :data:`_COLUMNS`."""

LEGACY_VOICE_NAME = "voice.m4a"
"""El nombre con el que la app sube sus notas de voz: reconoce las filas anteriores a ``voz``."""


def is_voice_note(file: File) -> bool:
    """Si el fichero es una nota de voz.

    Las filas nuevas lo dicen (``voz``); las anteriores a la columna se reconocen por cómo las
    sube la app: un audio llamado ``voice.m4a``. No se reescriben (sin migración de datos).
    """
    if file.voice is not None:
        return file.voice
    return file.mime.startswith("audio/") and file.name == LEGACY_VOICE_NAME


class SqliteFiles:
    """La tabla ``ficheros`` de ``gateway.db`` (esquema perezoso, una conexión por operación)."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._schema_ready = False
        self.lock = asyncio.Lock()
        """Serializa "escribir el fichero + registrar su fila" (guardar) contra "contar
        referencias + desvincular huérfanos" (borrar): sin él, un borrado que cuenta 0 entre
        las dos mitades de un guardado deduplicado borra el fichero al que la fila va a apuntar."""

    @property
    def thumbs_dir(self) -> Path:
        """Donde viven las miniaturas: junto a ``gateway.db`` (``app.data_dir``)."""
        return Path(self._db_path).parent / THUMBS_DIRNAME

    def _connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        return aiosqlite.connect(self._db_path)

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._connect() as db:
            for statement in _SCHEMA:
                await db.execute(statement)
            async with db.execute("PRAGMA table_info(ficheros)") as cur:
                columns = {str(row[1]) for row in await cur.fetchall()}
            for column, kind in _ADDED_COLUMNS:
                if column in columns:
                    continue
                try:
                    await db.execute(f"ALTER TABLE ficheros ADD COLUMN {column} {kind}")
                except sqlite3.OperationalError as exc:
                    # Otra instancia sobre la misma base la agregó entre el chequeo y el ALTER:
                    # ya está, que es lo que se quería. Cualquier otro error sube.
                    if "duplicate column name" not in str(exc).lower():
                        raise
            await db.commit()
        self._schema_ready = True

    async def register(self, file: File) -> None:
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                f"INSERT INTO ficheros ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file.file_id,
                    file.user_id,
                    file.session_id,
                    file.agent_id,
                    file.path,
                    file.name,
                    file.mime,
                    file.sha256,
                    file.size,
                    file.created.isoformat(),
                    file.message_id,
                    file.width,
                    file.height,
                    file.origin,
                    None if file.voice is None else int(file.voice),
                ),
            )
            await db.commit()

    async def get(self, file_id: str) -> File | None:
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLUMNS} FROM ficheros WHERE file_id = ?", (file_id,)
            ) as cur:
                row = await cur.fetchone()
        return _row(row) if row is not None else None

    async def list_by_session(self, user_id: str, session_id: str) -> list[File]:
        """Los ficheros de una sesión del usuario, del más viejo al más nuevo."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLUMNS} FROM ficheros WHERE usuario_id = ? AND session_id = ? "
                "ORDER BY creado, rowid",
                (user_id, session_id),
            ) as cur:
                rows = await cur.fetchall()
        return [_row(f) for f in rows]

    async def list_page(
        self,
        user_id: str,
        *,
        session_id: str | None = None,
        kind: FileKind | None = None,
        origin: str | None = None,
        query: str | None = None,
        after: tuple[str, int] | None = None,
        oldest_first: bool = False,
        limit: int,
    ) -> tuple[list[tuple[File, int]], bool]:
        """Una página de la biblioteca del usuario por ``(creado, rowid)``: del más nuevo al más
        viejo, o al revés con ``oldest_first``. Solo filas con sesión.

        ``after`` es ``(creado, rowid)`` de la última fila de la página anterior (o de un fichero
        dado): la página empieza ESTRICTAMENTE después en el orden pedido. Devuelve ``([(fichero, rowid)], hay_más)``;
        se pide una fila de más para saber si hay otra página sin adivinarlo por el conteo.
        """
        await self.ensure_schema()
        conditions = ["usuario_id = ?", "session_id IS NOT NULL"]
        params: list[object] = [user_id]
        if session_id is not None:
            conditions.append("session_id = ?")
            params.append(session_id)
        if kind is not None:
            if kind == "document":
                conditions.append(
                    "mime NOT LIKE 'image/%' AND mime NOT LIKE 'video/%' "
                    "AND mime NOT LIKE 'audio/%'"
                )
            else:
                conditions.append("mime LIKE ?")
                params.append(f"{kind}/%")
        if origin is not None:
            conditions.append("origen = ?")
            params.append(origin)
        if query:
            # ``instr`` sobre el texto plegado: sin comodines que escapar y con minúsculas
            # también fuera de ASCII (el ``LOWER`` de SQLite solo pliega ASCII).
            conditions.append("instr(fold(nombre), ?) > 0")
            params.append(query.casefold())
        if after is not None:
            beyond = ">" if oldest_first else "<"
            conditions.append(f"(creado {beyond} ? OR (creado = ? AND rowid {beyond} ?))")
            params.extend([after[0], after[0], after[1]])
        direction = "" if oldest_first else " DESC"
        async with self._connect() as db:
            await db.create_function("fold", 1, _fold, deterministic=True)
            async with db.execute(
                f"SELECT {_COLUMNS}, rowid FROM ficheros WHERE {' AND '.join(conditions)} "
                f"ORDER BY creado{direction}, rowid{direction} LIMIT ?",
                (*params, limit + 1),
            ) as cur:
                rows = list(await cur.fetchall())
        return [(_row(r), int(r[_ROWID])) for r in rows[:limit]], len(rows) > limit

    async def position(self, user_id: str, file_id: str) -> tuple[str, int] | None:
        """``(creado, rowid)`` de un fichero del usuario con sesión; ``None`` si no lo es."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT creado, rowid FROM ficheros "
                "WHERE file_id = ? AND usuario_id = ? AND session_id IS NOT NULL",
                (file_id, user_id),
            ) as cur:
                row = await cur.fetchone()
        return (str(row[0]), int(row[1])) if row is not None else None

    async def associate(self, file_ids: Sequence[str], message_id: int) -> None:
        """Guarda a qué fila de ``history.db`` pertenecen estos ficheros (al escribir el mensaje)."""
        if not file_ids:
            return
        await self.ensure_schema()
        marks = ", ".join("?" for _ in file_ids)
        async with self._connect() as db:
            await db.execute(
                f"UPDATE ficheros SET mensaje_id = ? WHERE file_id IN ({marks})",
                (message_id, *file_ids),
            )
            await db.commit()

    async def unresolved_origins(self) -> list[tuple[str, str, str, int]]:
        """``(file_id, agent_id, session_id, mensaje_id)`` de las filas sin ``origen`` que tienen
        sesión y mensaje: las únicas cuyo origen se puede deducir del historial."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT file_id, agent_id, session_id, mensaje_id FROM ficheros "
                "WHERE origen IS NULL AND session_id IS NOT NULL AND mensaje_id IS NOT NULL"
            ) as cur:
                return [(str(r[0]), str(r[1]), str(r[2]), int(r[3])) for r in await cur.fetchall()]

    async def set_origin(self, file_ids: Sequence[str], origin: str) -> int:
        """Fija ``origen`` en las filas que todavía no lo tienen (nunca pisa uno conocido)."""
        if not file_ids:
            return 0
        await self.ensure_schema()
        marks = ", ".join("?" for _ in file_ids)
        async with self._connect() as db:
            cursor = await db.execute(
                f"UPDATE ficheros SET origen = ? WHERE origen IS NULL AND file_id IN ({marks})",
                (origin, *file_ids),
            )
            await db.commit()
            return cursor.rowcount

    async def associated_messages(self, user_id: str, session_id: str) -> set[int]:
        """Las filas de ``history.db`` de la sesión que ya tienen ficheros asociados."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT DISTINCT mensaje_id FROM ficheros "
                "WHERE usuario_id = ? AND session_id = ? AND mensaje_id IS NOT NULL",
                (user_id, session_id),
            ) as cur:
                return {int(f[0]) for f in await cur.fetchall()}

    async def _delete_rows(
        self, where: str, params: tuple[object, ...]
    ) -> tuple[list[str], list[str]]:
        """Borra las filas que cumplen ``donde`` y devuelve ``(rutas, hashes)`` HUÉRFANOS.

        El disco es por contenido y se comparte entre filas, sesiones y usuarios: una ruta
        solo es huérfana si, tras borrar, NINGUNA fila (de nadie) la sigue referenciando. Un
        hash lo es cuando ninguna fila conserva ese contenido (de él cuelga la miniatura).
        Todo en una transacción, así que el conteo ve el estado ya borrado.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT DISTINCT ruta, sha256 FROM ficheros WHERE {where}", params
            ) as cur:
                found = [(str(row[0]), str(row[1])) for row in await cur.fetchall()]
            await db.execute(f"DELETE FROM ficheros WHERE {where}", params)
            orphans = []
            for path in {p for p, _ in found}:
                async with db.execute(
                    "SELECT COUNT(*) FROM ficheros WHERE ruta = ?", (path,)
                ) as cur2:
                    row = await cur2.fetchone()
                if row is not None and int(row[0]) == 0:
                    orphans.append(path)
            orphan_hashes = []
            for sha in {h for _, h in found}:
                async with db.execute(
                    "SELECT COUNT(*) FROM ficheros WHERE sha256 = ?", (sha,)
                ) as cur3:
                    row = await cur3.fetchone()
                if row is not None and int(row[0]) == 0:
                    orphan_hashes.append(sha)
            await db.commit()
        return orphans, orphan_hashes

    async def delete_by_session(self, user_id: str, session_id: str) -> list[str]:
        """Borra las filas de ``ficheros`` de la sesión y devuelve las rutas HUÉRFANAS."""
        orphans, _ = await self._delete_rows(
            "usuario_id = ? AND session_id = ?", (user_id, session_id)
        )
        return orphans

    async def _delete_and_unlink(
        self, where: str, params: tuple[object, ...], directory: Path
    ) -> None:
        async with self.lock:
            orphans, orphan_hashes = await self._delete_rows(where, params)
            for path in orphans:
                await asyncio.to_thread(unlink, path, directory)
            await asyncio.to_thread(remove_thumbnails, self.thumbs_dir, orphan_hashes)

    async def delete_session_with_disk(
        self, user_id: str, session_id: str, directory: Path
    ) -> None:
        """Borra las filas de la sesión y desvincula del disco las rutas que quedaron huérfanas."""
        await self._delete_and_unlink(
            "usuario_id = ? AND session_id = ?", (user_id, session_id), directory
        )

    async def erase_from_message(
        self, user_id: str, session_id: str, from_id: int, directory: Path
    ) -> None:
        """Borra las filas de la sesión asociadas a un mensaje con ``id >= from_id`` y
        desvincula del disco las rutas que quedaron huérfanas (rebobinar)."""
        await self._delete_and_unlink(
            "usuario_id = ? AND session_id = ? AND mensaje_id >= ?",
            (user_id, session_id, from_id),
            directory,
        )

    async def discard(self, file_ids: list[str], directory: Path) -> None:
        """Descarta ficheros recién guardados que nunca llegaron a un mensaje (misma regla)."""
        if not file_ids:
            return
        marks = ", ".join("?" for _ in file_ids)
        await self._delete_and_unlink(f"file_id IN ({marks})", tuple(file_ids), directory)


def unlink(path: str, directory: Path) -> None:
    """Borra ``ruta`` del disco SOLO si es un fichero real dentro de ``directorio``.

    La ruta sale de la base de datos: una fila vieja o corrupta no puede apuntar el borrado
    a otro lado. Sin enlaces simbólicos y con el padre exacto ``<workspace>/gateway``.
    """
    candidate = Path(path)
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return
        if candidate.resolve().parent != directory:
            logger.warning("Gateway: se omite borrar un fichero fuera de %s", directory)
            return
        os.unlink(candidate)
    except OSError as exc:
        logger.warning("Gateway: no se pudo borrar un fichero (%s)", type(exc).__name__)


def _dump(target: Path, chunks: Iterator[bytes], ext: str) -> tuple[str, int, Path]:
    """Escribe ``trozos`` en ``destino/<sha256>.<ext>`` (síncrono: corre en un hilo).

    Va a un temporal del mismo directorio mientras calcula el hash y lo renombra al final:
    un corte a medias nunca deja un fichero con nombre de hash y contenido incompleto. Si
    ya existe uno con ese hash (mismo contenido) se reutiliza.
    """
    target.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    fd, temporal = tempfile.mkstemp(dir=target, prefix=".subida-")
    try:
        with os.fdopen(fd, "wb") as output:
            for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                output.write(chunk)
        sha = digest.hexdigest()
        final = target / f"{sha}.{ext}"
        if final.exists():
            os.unlink(temporal)
        else:
            os.replace(temporal, final)
    except BaseException:
        if os.path.exists(temporal):
            os.unlink(temporal)
        raise
    return sha, size, final


def _read_chunks(source: Path) -> Iterator[bytes]:
    with source.open("rb") as f:
        while chunk := f.read(_CHUNK):
            yield chunk


class FileStore:
    """Guarda adjuntos en el workspace del agente y los registra en ``ficheros``."""

    def __init__(
        self,
        files: SqliteFiles,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.files = files
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def _register(
        self,
        *,
        sha: str,
        size: int,
        path: Path,
        user_id: str,
        session_id: str | None,
        agent_id: str,
        name: str,
        mime: str,
        origin: str,
        voice: bool = False,
    ) -> File:
        dimensions = await asyncio.to_thread(image_dimensions, path, mime)
        file = File(
            file_id=secrets.token_urlsafe(24),
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            path=str(path),
            name=name,
            mime=mime,
            sha256=sha,
            size=size,
            created=self._clock(),
            width=dimensions[0] if dimensions else None,
            height=dimensions[1] if dimensions else None,
            origin=origin,
            voice=voice,
        )
        await self.files.register(file)
        return file

    @staticmethod
    def _target(workspace: str) -> Path:
        return Path(workspace).expanduser().resolve() / "gateway"

    async def discard(self, workspace: str, saved: list[File]) -> None:
        """Quita filas y huérfanos de ficheros guardados para un mensaje que no se lanzó."""
        await self.files.discard([f.file_id for f in saved], self._target(workspace))

    async def save(
        self,
        *,
        workspace: str,
        user_id: str,
        session_id: str | None,
        agent_id: str,
        name: str | None,
        mime: str | None,
        data: bytes,
        voice: bool = False,
    ) -> File:
        """Guarda los bytes de un adjunto subido por la app (``voice``: llegó como nota de voz)."""
        clean = safe_name(name)
        kind = safe_mime(mime, clean)
        async with self.files.lock:
            sha, size, path = await asyncio.to_thread(
                _dump, self._target(workspace), iter((data,)), _extension(clean, kind)
            )
            return await self._register(
                sha=sha,
                size=size,
                path=path,
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id,
                name=clean,
                mime=kind,
                origin=ORIGIN_USER,
                voice=voice,
            )

    async def copy(
        self,
        *,
        workspace: str,
        user_id: str,
        session_id: str | None,
        agent_id: str,
        source: Path,
    ) -> File:
        """Copia un fichero que el agente quiere entregar: el original no se toca.

        Raises:
            FileNotFoundError: ``origen`` no existe o no es un fichero.
        """
        if not source.is_file():
            raise FileNotFoundError(f"El fichero no existe: {source}")
        clean = safe_name(source.name)
        kind = safe_mime(None, clean)
        async with self.files.lock:
            sha, size, path = await asyncio.to_thread(
                lambda: _dump(
                    self._target(workspace), _read_chunks(source), _extension(clean, kind)
                )
            )
            return await self._register(
                sha=sha,
                size=size,
                path=path,
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id,
                name=clean,
                mime=kind,
                origin=ORIGIN_AGENT,
            )
