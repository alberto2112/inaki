"""Ficheros del canal Android: la tabla ``ficheros`` de ``android.db`` y su almacén en disco.

Cada adjunto (subido por la app o enviado por el agente) vive UNA vez en disco, en
``<workspace>/android/<sha256>.<ext>``, y tiene una fila por (usuario, sesión) con un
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
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)

NOMBRE_MAXIMO = 120
"""Caracteres máximos del nombre que se guarda y se muestra."""
NOMBRE_POR_DEFECTO = "fichero"
MIME_POR_DEFECTO = "application/octet-stream"
_TROZO = 1024 * 1024

_ESQUEMA = (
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
        mensaje_id INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_ficheros_sesion ON ficheros(usuario_id, session_id)",
)

_MIME_VALIDO = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$"
)
_EXT_VALIDA = re.compile(r"^[a-z0-9]{1,10}$")


def nombre_seguro(nombre: str | None) -> str:
    """El nombre de un fichero para mostrar: sin rutas, sin control ni comillas, acotado.

    Quita todo lo que precede a la última barra (``/`` o ``\\``), los caracteres no
    imprimibles y las comillas (rompen ``Content-Disposition``), y los puntos iniciales
    (``..`` no es un nombre). Sin nada utilizable devuelve ``fichero``.
    """
    base = (nombre or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(c for c in base if c.isprintable() and c != '"').strip().lstrip(".").strip()
    return base[:NOMBRE_MAXIMO] or NOMBRE_POR_DEFECTO


def mime_seguro(declarado: str | None, nombre: str) -> str:
    """El mime declarado si tiene forma de mime; si no, el que sugiere el nombre."""
    if declarado:
        candidato = declarado.split(";", 1)[0].strip().lower()
        if _MIME_VALIDO.match(candidato):
            return candidato
    return mimetypes.guess_type(nombre)[0] or MIME_POR_DEFECTO


def _extension(nombre: str, mime: str) -> str:
    """La extensión del fichero en disco: la del nombre si es alfanumérica, si no la del mime."""
    sufijo = Path(nombre).suffix.lstrip(".").lower()
    if _EXT_VALIDA.match(sufijo):
        return sufijo
    adivinada = (mimetypes.guess_extension(mime) or "").lstrip(".").lower()
    return adivinada if _EXT_VALIDA.match(adivinada) else "bin"


def tipo_de_adjunto(mime: str) -> str:
    """El tipo de la gramática de attachments para un mime: ``photo``/``audio``/``video``/``file``."""
    principal = mime.split("/", 1)[0]
    if principal == "image":
        return "photo"
    if principal in ("audio", "video"):
        return principal
    return "file"


@dataclass(frozen=True)
class Fichero:
    file_id: str
    usuario_id: str
    session_id: str | None
    agent_id: str
    ruta: str
    nombre: str
    mime: str
    sha256: str
    tamano: int
    creado: datetime
    mensaje_id: int | None = None
    """Fila de ``history.db`` del mensaje que lo trae; ``None`` si todavía (o ya) no se sabe."""

    def a_json(self) -> dict[str, object]:
        """Lo que la app necesita para listar y bajar el adjunto."""
        return {
            "file_id": self.file_id,
            "nombre": self.nombre,
            "mime": self.mime,
            "tamano": self.tamano,
        }


def _fila(f: Any) -> Fichero:
    return Fichero(
        file_id=str(f[0]),
        usuario_id=str(f[1]),
        session_id=str(f[2]) if f[2] is not None else None,
        agent_id=str(f[3]),
        ruta=str(f[4]),
        nombre=str(f[5]),
        mime=str(f[6]),
        sha256=str(f[7]),
        tamano=int(f[8]),
        creado=datetime.fromisoformat(str(f[9])),
        mensaje_id=int(f[10]) if f[10] is not None else None,
    )


_COLUMNAS = (
    "file_id, usuario_id, session_id, agent_id, ruta, nombre, mime, sha256, tamano, creado, "
    "mensaje_id"
)


class SqliteFicheros:
    """La tabla ``ficheros`` de ``android.db`` (esquema perezoso, una conexión por operación)."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._schema_ready = False
        self.candado = asyncio.Lock()
        """Serializa "escribir el fichero + registrar su fila" (guardar) contra "contar
        referencias + desvincular huérfanos" (borrar): sin él, un borrado que cuenta 0 entre
        las dos mitades de un guardado deduplicado borra el fichero al que la fila va a apuntar."""

    def _connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        return aiosqlite.connect(self._db_path)

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._connect() as db:
            for sentencia in _ESQUEMA:
                await db.execute(sentencia)
            # Una ``android.db`` anterior a la asociación fichero→mensaje no trae la columna.
            async with db.execute("PRAGMA table_info(ficheros)") as cur:
                columnas = {str(fila[1]) for fila in await cur.fetchall()}
            if "mensaje_id" not in columnas:
                await db.execute("ALTER TABLE ficheros ADD COLUMN mensaje_id INTEGER")
            await db.commit()
        self._schema_ready = True

    async def registrar(self, fichero: Fichero) -> None:
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                f"INSERT INTO ficheros ({_COLUMNAS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fichero.file_id,
                    fichero.usuario_id,
                    fichero.session_id,
                    fichero.agent_id,
                    fichero.ruta,
                    fichero.nombre,
                    fichero.mime,
                    fichero.sha256,
                    fichero.tamano,
                    fichero.creado.isoformat(),
                    fichero.mensaje_id,
                ),
            )
            await db.commit()

    async def obtener(self, file_id: str) -> Fichero | None:
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLUMNAS} FROM ficheros WHERE file_id = ?", (file_id,)
            ) as cur:
                fila = await cur.fetchone()
        return _fila(fila) if fila is not None else None

    async def listar_por_sesion(self, usuario_id: str, session_id: str) -> list[Fichero]:
        """Los ficheros de una sesión del usuario, del más viejo al más nuevo."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLUMNAS} FROM ficheros WHERE usuario_id = ? AND session_id = ? "
                "ORDER BY creado, rowid",
                (usuario_id, session_id),
            ) as cur:
                filas = await cur.fetchall()
        return [_fila(f) for f in filas]

    async def asociar(self, file_ids: Sequence[str], mensaje_id: int) -> None:
        """Guarda a qué fila de ``history.db`` pertenecen estos ficheros (al escribir el mensaje)."""
        if not file_ids:
            return
        await self.ensure_schema()
        marcas = ", ".join("?" for _ in file_ids)
        async with self._connect() as db:
            await db.execute(
                f"UPDATE ficheros SET mensaje_id = ? WHERE file_id IN ({marcas})",
                (mensaje_id, *file_ids),
            )
            await db.commit()

    async def mensajes_asociados(self, usuario_id: str, session_id: str) -> set[int]:
        """Las filas de ``history.db`` de la sesión que ya tienen ficheros asociados."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT DISTINCT mensaje_id FROM ficheros "
                "WHERE usuario_id = ? AND session_id = ? AND mensaje_id IS NOT NULL",
                (usuario_id, session_id),
            ) as cur:
                return {int(f[0]) for f in await cur.fetchall()}

    async def _borrar_filas(self, donde: str, parametros: tuple[object, ...]) -> list[str]:
        """Borra las filas que cumplen ``donde`` y devuelve las rutas que quedaron HUÉRFANAS.

        El disco es por contenido y se comparte entre filas, sesiones y usuarios: una ruta
        solo es huérfana si, tras borrar, NINGUNA fila (de nadie) la sigue referenciando.
        Todo en una transacción, así que el conteo ve el estado ya borrado.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT DISTINCT ruta FROM ficheros WHERE {donde}", parametros
            ) as cur:
                rutas = [str(fila[0]) for fila in await cur.fetchall()]
            await db.execute(f"DELETE FROM ficheros WHERE {donde}", parametros)
            huerfanas = []
            for ruta in rutas:
                async with db.execute(
                    "SELECT COUNT(*) FROM ficheros WHERE ruta = ?", (ruta,)
                ) as cur2:
                    fila = await cur2.fetchone()
                if fila is not None and int(fila[0]) == 0:
                    huerfanas.append(ruta)
            await db.commit()
        return huerfanas

    async def borrar_por_sesion(self, usuario_id: str, session_id: str) -> list[str]:
        """Borra las filas de ``ficheros`` de la sesión y devuelve las rutas HUÉRFANAS."""
        return await self._borrar_filas(
            "usuario_id = ? AND session_id = ?", (usuario_id, session_id)
        )

    async def _borrar_y_desvincular(
        self, donde: str, parametros: tuple[object, ...], directorio: Path
    ) -> None:
        async with self.candado:
            huerfanas = await self._borrar_filas(donde, parametros)
            for ruta in huerfanas:
                await asyncio.to_thread(desvincular, ruta, directorio)

    async def borrar_sesion_con_disco(
        self, usuario_id: str, session_id: str, directorio: Path
    ) -> None:
        """Borra las filas de la sesión y desvincula del disco las rutas que quedaron huérfanas."""
        await self._borrar_y_desvincular(
            "usuario_id = ? AND session_id = ?", (usuario_id, session_id), directorio
        )

    async def descartar(self, file_ids: list[str], directorio: Path) -> None:
        """Descarta ficheros recién guardados que nunca llegaron a un mensaje (misma regla)."""
        if not file_ids:
            return
        marcas = ", ".join("?" for _ in file_ids)
        await self._borrar_y_desvincular(f"file_id IN ({marcas})", tuple(file_ids), directorio)


def desvincular(ruta: str, directorio: Path) -> None:
    """Borra ``ruta`` del disco SOLO si es un fichero real dentro de ``directorio``.

    La ruta sale de la base de datos: una fila vieja o corrupta no puede apuntar el borrado
    a otro lado. Sin enlaces simbólicos y con el padre exacto ``<workspace>/android``.
    """
    candidato = Path(ruta)
    try:
        if candidato.is_symlink() or not candidato.is_file():
            return
        if candidato.resolve().parent != directorio:
            logger.warning("Android: se omite borrar un fichero fuera de %s", directorio)
            return
        os.unlink(candidato)
    except OSError as exc:
        logger.warning("Android: no se pudo borrar un fichero (%s)", type(exc).__name__)


def _volcar(destino: Path, trozos: Iterator[bytes], ext: str) -> tuple[str, int, Path]:
    """Escribe ``trozos`` en ``destino/<sha256>.<ext>`` (síncrono: corre en un hilo).

    Va a un temporal del mismo directorio mientras calcula el hash y lo renombra al final:
    un corte a medias nunca deja un fichero con nombre de hash y contenido incompleto. Si
    ya existe uno con ese hash (mismo contenido) se reutiliza.
    """
    destino.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    tamano = 0
    fd, temporal = tempfile.mkstemp(dir=destino, prefix=".subida-")
    try:
        with os.fdopen(fd, "wb") as salida:
            for trozo in trozos:
                digest.update(trozo)
                tamano += len(trozo)
                salida.write(trozo)
        sha = digest.hexdigest()
        final = destino / f"{sha}.{ext}"
        if final.exists():
            os.unlink(temporal)
        else:
            os.replace(temporal, final)
    except BaseException:
        if os.path.exists(temporal):
            os.unlink(temporal)
        raise
    return sha, tamano, final


def _leer_trozos(origen: Path) -> Iterator[bytes]:
    with origen.open("rb") as f:
        while trozo := f.read(_TROZO):
            yield trozo


class AlmacenFicheros:
    """Guarda adjuntos en el workspace del agente y los registra en ``ficheros``."""

    def __init__(
        self,
        ficheros: SqliteFicheros,
        *,
        reloj: Callable[[], datetime] | None = None,
    ) -> None:
        self.ficheros = ficheros
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))

    async def _registrar(
        self,
        *,
        sha: str,
        tamano: int,
        ruta: Path,
        usuario_id: str,
        session_id: str | None,
        agent_id: str,
        nombre: str,
        mime: str,
    ) -> Fichero:
        fichero = Fichero(
            file_id=secrets.token_urlsafe(24),
            usuario_id=usuario_id,
            session_id=session_id,
            agent_id=agent_id,
            ruta=str(ruta),
            nombre=nombre,
            mime=mime,
            sha256=sha,
            tamano=tamano,
            creado=self._reloj(),
        )
        await self.ficheros.registrar(fichero)
        return fichero

    @staticmethod
    def _destino(workspace: str) -> Path:
        return Path(workspace).expanduser().resolve() / "android"

    async def descartar(self, workspace: str, guardados: list[Fichero]) -> None:
        """Quita filas y huérfanos de ficheros guardados para un mensaje que no se lanzó."""
        await self.ficheros.descartar([f.file_id for f in guardados], self._destino(workspace))

    async def guardar(
        self,
        *,
        workspace: str,
        usuario_id: str,
        session_id: str | None,
        agent_id: str,
        nombre: str | None,
        mime: str | None,
        datos: bytes,
    ) -> Fichero:
        """Guarda los bytes de un adjunto subido por la app."""
        limpio = nombre_seguro(nombre)
        tipo = mime_seguro(mime, limpio)
        async with self.ficheros.candado:
            sha, tamano, ruta = await asyncio.to_thread(
                _volcar, self._destino(workspace), iter((datos,)), _extension(limpio, tipo)
            )
            return await self._registrar(
                sha=sha,
                tamano=tamano,
                ruta=ruta,
                usuario_id=usuario_id,
                session_id=session_id,
                agent_id=agent_id,
                nombre=limpio,
                mime=tipo,
            )

    async def copiar(
        self,
        *,
        workspace: str,
        usuario_id: str,
        session_id: str | None,
        agent_id: str,
        origen: Path,
    ) -> Fichero:
        """Copia un fichero que el agente quiere entregar: el original no se toca.

        Raises:
            FileNotFoundError: ``origen`` no existe o no es un fichero.
        """
        if not origen.is_file():
            raise FileNotFoundError(f"El fichero no existe: {origen}")
        limpio = nombre_seguro(origen.name)
        tipo = mime_seguro(None, limpio)
        async with self.ficheros.candado:
            sha, tamano, ruta = await asyncio.to_thread(
                lambda: _volcar(
                    self._destino(workspace), _leer_trozos(origen), _extension(limpio, tipo)
                )
            )
            return await self._registrar(
                sha=sha,
                tamano=tamano,
                ruta=ruta,
                usuario_id=usuario_id,
                session_id=session_id,
                agent_id=agent_id,
                nombre=limpio,
                mime=tipo,
            )
