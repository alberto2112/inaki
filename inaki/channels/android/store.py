"""``android.db``: dispositivos emparejados.

Un dispositivo es la CERRADURA de una puerta: guarda el hash del token de
dispositivo y nada más. El dueño sale del vínculo ``("android", device_id)`` en la
identidad; sin vínculo el token no autentica, así que un ``unlink`` o un ``revoke``
cortan el acceso en la petición siguiente. El token NUNCA se guarda en claro.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

_CREATE_DISPOSITIVOS = """
CREATE TABLE IF NOT EXISTS dispositivos (
    device_id    TEXT PRIMARY KEY,
    nombre       TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    creado       TEXT NOT NULL,
    ultimo_uso   TEXT
);
"""


@dataclass(frozen=True)
class Dispositivo:
    device_id: str
    nombre: str
    token_sha256: str
    creado: datetime
    ultimo_uso: datetime | None


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


class SqliteDispositivos:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._schema_ready = False

    @property
    def ruta(self) -> str:
        """Fichero de ``android.db`` (lo comparten ``dispositivos``, ``sesiones`` y ``eventos``)."""
        return self._db_path

    def _connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        return aiosqlite.connect(self._db_path)

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._connect() as db:
            await db.execute(_CREATE_DISPOSITIVOS)
            await db.commit()
        self._schema_ready = True
        logger.debug("android.db schema listo: %s", self._db_path)

    async def crear(self, device_id: str, nombre: str, token_sha256: str) -> None:
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO dispositivos (device_id, nombre, token_sha256, creado) "
                "VALUES (?, ?, ?, ?)",
                (device_id, nombre, token_sha256, _ahora()),
            )
            await db.commit()

    async def buscar_por_hash(self, token_sha256: str) -> Dispositivo | None:
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT device_id, nombre, token_sha256, creado, ultimo_uso "
                "FROM dispositivos WHERE token_sha256 = ?",
                (token_sha256,),
            ) as cur:
                fila = await cur.fetchone()
        if fila is None:
            return None
        return Dispositivo(
            device_id=fila[0],
            nombre=fila[1],
            token_sha256=fila[2],
            creado=datetime.fromisoformat(fila[3]),
            ultimo_uso=datetime.fromisoformat(fila[4]) if fila[4] else None,
        )

    async def tocar(self, device_id: str) -> None:
        """Marca ``ultimo_uso`` = ahora."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "UPDATE dispositivos SET ultimo_uso = ? WHERE device_id = ?",
                (_ahora(), device_id),
            )
            await db.commit()

    async def borrar(self, device_id: str) -> None:
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute("DELETE FROM dispositivos WHERE device_id = ?", (device_id,))
            await db.commit()

    async def listar_ids(self) -> list[str]:
        """Los ``device_id`` emparejados: la forma de llegar a un usuario sin un lookup por id.

        La compuerta de identidad resuelve ``(canal, id_externo)``, no usuarios; el camino
        proactivo recorre estas puertas para encontrar al dueño de un ``<usuario>``.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute("SELECT device_id FROM dispositivos ORDER BY creado") as cur:
                filas = await cur.fetchall()
        return [f[0] for f in filas]
