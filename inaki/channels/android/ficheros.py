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
from collections.abc import Callable, Iterator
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
        creado     TEXT NOT NULL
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
    )


_COLUMNAS = "file_id, usuario_id, session_id, agent_id, ruta, nombre, mime, sha256, tamano, creado"


class SqliteFicheros:
    """La tabla ``ficheros`` de ``android.db`` (esquema perezoso, una conexión por operación)."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._schema_ready = False

    def _connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        return aiosqlite.connect(self._db_path)

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._connect() as db:
            for sentencia in _ESQUEMA:
                await db.execute(sentencia)
            await db.commit()
        self._schema_ready = True

    async def registrar(self, fichero: Fichero) -> None:
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                f"INSERT INTO ficheros ({_COLUMNAS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
