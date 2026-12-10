"""Adjuntos temporales de un chat efímero: ``<workspace>/gateway/efimeras/<eph_id>/``.

Es lo ÚNICO de un turno efímero que toca el disco. A diferencia del almacén persistente
(``ficheros``: sha256 compartido y fila por adjunto) acá no hay dedupe ni registro: el
borrado tiene que ser TOTAL, así que cada ``eph_id`` tiene su carpeta y se borra entera
(``DELETE /v1/ephemeral/{eph_id}`` o el barrido por TTL).

Toda ruta que se borra pasa por ``_borrable`` (invariante de ``GestorDeWorkdirs.borrar``):
hijo directo de la raíz efímera, nombre con la forma de un ``eph_id``, ni la ruta ni su
padre symlink. Una carpeta que no cumple se deja intacta.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from inaki.channels.gateway.errores import ErrorApi
from inaki.channels.gateway.ficheros import _extension, mime_seguro, nombre_seguro

logger = logging.getLogger(__name__)

EPH_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
"""Forma de un ``eph_id``: opaco, lo genera el cliente. Es también la compuerta de nombres de
carpeta: nada con otra forma se crea ni se borra."""
DUENO = ".dueno"
"""Fichero de la carpeta con el ``usuario_id`` que la creó: la fuente de verdad de la
propiedad (sobrevive a un reinicio y no hay mapa en memoria que crezca)."""
BARRIDO_CADA_SEGUNDOS = 3600.0
NOMBRE_MAX_BYTES = 200
"""Bytes máximos (UTF-8) del nombre en disco ``{hex}-{nombre}.{ext}``: los sistemas de ficheros
limitan el componente a 255 bytes y un nombre multibyte los gasta antes que los caracteres."""
_PREFIJO_BYTES = 9  # ``secrets.token_hex(4)`` + ``-``


@dataclass(frozen=True)
class Guardado:
    """Un adjunto ya en disco."""

    ruta: Path
    nombre: str
    mime: str
    carpeta_nueva: bool = False
    """``True`` si la petición que lo guardó creó la carpeta del chat."""


def _raiz(workspace: str) -> Path | None:
    """``<workspace>/gateway/efimeras`` resuelta, o ``None`` si el agente no tiene workspace."""
    if not workspace or not workspace.strip():
        return None
    return Path(workspace).expanduser().resolve() / "gateway" / "efimeras"


def _raices(workspaces: Iterable[str]) -> list[Path]:
    """Las raíces distintas (varios agentes pueden compartir workspace)."""
    vistas: dict[Path, None] = {}
    for ws in workspaces:
        raiz = _raiz(ws)
        if raiz is not None:
            vistas[raiz] = None
    return list(vistas)


def _camino_con_enlaces(raiz: Path) -> bool:
    """``True`` si algún componente entre el workspace y la carpeta del chat es un symlink.

    ``raiz`` es ``<workspace>/gateway/efimeras`` y el workspace ya viene resuelto: quedan
    ``gateway`` y ``efimeras``. Un ``gateway`` enlazado haría pasar por propia una carpeta
    de otro sitio (su ``resolve()`` coincidiría con el de la raíz).
    """
    return raiz.is_symlink() or raiz.parent.is_symlink()


def _borrable(raiz: Path, hijo: Path) -> bool:
    """La compuerta del ``rmtree``: nunca se borra una ruta que no pasa todo esto."""
    if not EPH_ID.match(hijo.name):
        return False
    if hijo.parent != raiz or _camino_con_enlaces(raiz) or hijo.is_symlink():
        return False
    try:
        return hijo.is_dir() and hijo.resolve().parent == raiz.resolve()
    except OSError:
        return False


def _dueno(carpeta: Path) -> str | None:
    try:
        return (carpeta / DUENO).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _ultimo_toque(carpeta: Path) -> float:
    """El mtime más reciente de la carpeta y de lo que contiene (se escribe plano)."""
    ultimo = carpeta.lstat().st_mtime
    with os.scandir(carpeta) as it:
        for entrada in it:
            try:
                ultimo = max(ultimo, entrada.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
    return ultimo


def _escribir(
    raiz: Path, eph_id: str, usuario_id: str, nombre: str, mime: str, datos: bytes
) -> Guardado:
    if _camino_con_enlaces(raiz):
        raise ErrorApi(422, "adjuntos_no_disponibles", "Este agente no admite adjuntos temporales.")
    carpeta = raiz / eph_id
    nueva = False
    if carpeta.is_symlink():
        raise ErrorApi(409, "eph_id_en_uso", "Ese identificador de conversación no está libre.")
    if carpeta.exists():
        if _dueno(carpeta) != usuario_id:
            raise ErrorApi(409, "eph_id_en_uso", "Ese identificador de conversación no está libre.")
    else:
        carpeta.mkdir(parents=True, mode=0o700, exist_ok=True)
        nueva = True
        if not (carpeta / DUENO).exists():
            (carpeta / DUENO).write_text(usuario_id, encoding="utf-8")
    ext = _extension(nombre, mime)
    base = nombre if nombre.lower().endswith(f".{ext}") else f"{nombre}.{ext}"
    destino = carpeta / f"{secrets.token_hex(4)}-{_acotar(base, ext)}"
    fd = os.open(destino, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as salida:
        salida.write(datos)
    return Guardado(destino, nombre, mime, nueva)


def _acotar(base: str, ext: str) -> str:
    """``base`` (que termina en ``.ext``) recortada para que, con el prefijo, el nombre en
    disco no pase de ``NOMBRE_MAX_BYTES`` bytes; la extensión se conserva."""
    presupuesto = NOMBRE_MAX_BYTES - _PREFIJO_BYTES
    if len(base.encode("utf-8")) <= presupuesto:
        return base
    sufijo = f".{ext}" if base.lower().endswith(f".{ext}") else ""
    tronco = base[: len(base) - len(sufijo)]
    cupo = max(presupuesto - len(sufijo.encode("utf-8")), 1)
    recortado = tronco.encode("utf-8")[:cupo].decode("utf-8", errors="ignore")
    return f"{recortado or 'f'}{sufijo}"


class AlmacenEfimero:
    """Guarda, borra y barre las carpetas efímeras."""

    def __init__(self, *, reloj: Callable[[], float] | None = None) -> None:
        self._reloj = reloj or time.time

    async def guardar(
        self,
        *,
        workspace: str,
        usuario_id: str,
        eph_id: str,
        nombre: str | None,
        mime: str | None,
        datos: bytes,
    ) -> Guardado:
        """Guarda un adjunto del chat ``eph_id``.

        Raises:
            ErrorApi: 422 si el agente no tiene workspace; 409 si la carpeta es de otro
                usuario (o un symlink).
        """
        raiz = _raiz(workspace)
        if raiz is None or not EPH_ID.match(eph_id):
            raise ErrorApi(
                422, "adjuntos_no_disponibles", "Este agente no admite adjuntos temporales."
            )
        limpio = nombre_seguro(nombre)
        tipo = mime_seguro(mime, limpio)
        return await asyncio.to_thread(_escribir, raiz, eph_id, usuario_id, limpio, tipo, datos)

    def referencias(self, workspace: str, eph_id: str) -> dict[str, str]:
        """``ruta → file:<nombre en disco>`` de los adjuntos del chat ``eph_id``.

        Un adjunto efímero no tiene ``file_id`` ni se descarga: lo único que lo identifica es
        su nombre en disco (único: lleva un prefijo aleatorio). Es lo que sale hacia la app
        en lugar de la ruta del servidor. Sin carpeta o sin workspace, no hay nada.
        """
        raiz = _raiz(workspace)
        if raiz is None or not EPH_ID.match(eph_id):
            return {}
        try:
            return {
                str(p): f"file:{p.name}"
                for p in (raiz / eph_id).iterdir()
                if p.name != DUENO and p.is_file()
            }
        except OSError:
            return {}

    async def borrar(self, workspaces: Iterable[str], eph_id: str, usuario_id: str) -> bool:
        """Borra la carpeta de ``eph_id`` si es de ``usuario_id``; ``False`` si no hay nada
        suyo que borrar (desconocida o ajena: indistinguibles a propósito)."""
        if not EPH_ID.match(eph_id):
            return False
        return await asyncio.to_thread(self._borrar, _raices(workspaces), eph_id, usuario_id)

    @staticmethod
    def _borrar(raices: list[Path], eph_id: str, usuario_id: str) -> bool:
        borrado = False
        for raiz in raices:
            carpeta = raiz / eph_id
            if not _borrable(raiz, carpeta) or _dueno(carpeta) != usuario_id:
                continue
            try:
                shutil.rmtree(carpeta)
            except OSError as exc:
                # Solo la clase: el texto del SO lleva rutas, y no se devuelve al cliente.
                logger.error(
                    "Gateway: no se pudo borrar la carpeta efímera de un chat (%s)",
                    type(exc).__name__,
                )
                raise ErrorApi(
                    500, "borrado_fallido", "No se pudo borrar la conversación efímera."
                ) from None
            borrado = True
        return borrado

    def descartar(self, guardados: Iterable[Guardado]) -> None:
        """Deshace lo que UNA petición guardó (síncrono: corre también al cancelarse).

        Borra sus ficheros y, si la petición creó la carpeta y quedó vacía, la carpeta (por
        la misma compuerta que cualquier borrado). Nunca propaga: es limpieza.
        """
        lista = list(guardados)
        for g in lista:
            try:
                g.ruta.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "Gateway: no se pudo descartar un adjunto efímero (%s)", type(exc).__name__
                )
        for carpeta in {g.ruta.parent for g in lista if g.carpeta_nueva}:
            try:
                resto = {p.name for p in carpeta.iterdir()}
                if resto <= {DUENO} and _borrable(carpeta.parent, carpeta):
                    shutil.rmtree(carpeta)
            except OSError as exc:
                logger.warning(
                    "Gateway: no se pudo descartar una carpeta efímera (%s)", type(exc).__name__
                )

    async def barrer(self, workspaces: Iterable[str], ttl_horas: float) -> int:
        """Borra las carpetas sin tocar desde hace más de ``ttl_horas``; devuelve cuántas."""
        return await asyncio.to_thread(self._barrer, _raices(workspaces), ttl_horas)

    def _barrer(self, raices: list[Path], ttl_horas: float) -> int:
        limite = self._reloj() - ttl_horas * 3600
        borradas = 0
        for raiz in raices:
            if not raiz.is_dir() or raiz.is_symlink():
                continue
            try:
                hijos = list(raiz.iterdir())
            except OSError:
                logger.warning("Gateway: no se pudo listar la raíz de adjuntos efímeros")
                continue
            for hijo in hijos:
                try:
                    if not _borrable(raiz, hijo) or _ultimo_toque(hijo) >= limite:
                        continue
                    shutil.rmtree(hijo)
                    borradas += 1
                except OSError:
                    logger.warning("Gateway: no se pudo borrar una carpeta efímera vencida")
        if borradas:
            logger.info("Gateway: %d carpeta(s) de adjuntos efímeros vencidas borradas", borradas)
        return borradas

    async def bucle_barrido(
        self,
        workspaces: Iterable[str],
        ttl_horas: float,
        cada_segundos: float = BARRIDO_CADA_SEGUNDOS,
    ) -> None:
        """Barre al arrancar y luego periódicamente, hasta que lo cancelen."""
        lista = list(workspaces)
        while True:
            try:
                await self.barrer(lista, ttl_horas)
            except Exception:  # noqa: BLE001 — un barrido fallido no tumba la tarea de fondo
                logger.exception("Gateway: falló el barrido de adjuntos efímeros")
            await asyncio.sleep(cada_segundos)
