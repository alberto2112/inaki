"""Adjuntos temporales de un chat efímero: ``<workspace>/gateway/efimeras/<eph_id>/``.

Es lo ÚNICO de un turno efímero que toca el disco. A diferencia del almacén persistente
(``ficheros``: sha256 compartido y fila por adjunto) acá no hay dedupe ni registro: el
borrado tiene que ser TOTAL, así que cada ``eph_id`` tiene su carpeta y se borra entera
(``DELETE /v1/ephemeral/{eph_id}`` o el barrido por TTL).

Toda ruta que se borra pasa por ``_deletable`` (invariante de ``WorkdirManager.delete``):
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

from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import _extension, safe_mime, safe_name

logger = logging.getLogger(__name__)

EPH_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
"""Forma de un ``eph_id``: opaco, lo genera el cliente. Es también la compuerta de nombres de
carpeta: nada con otra forma se crea ni se borra."""
OWNER = ".dueno"
"""Fichero de la carpeta con el ``usuario_id`` que la creó: la fuente de verdad de la
propiedad (sobrevive a un reinicio y no hay mapa en memoria que crezca)."""
SWEEP_EVERY_SECONDS = 3600.0
NAME_MAX_BYTES = 200
"""Bytes máximos (UTF-8) del nombre en disco ``{hex}-{nombre}.{ext}``: los sistemas de ficheros
limitan el componente a 255 bytes y un nombre multibyte los gasta antes que los caracteres."""
_PREFIX_BYTES = 9  # ``secrets.token_hex(4)`` + ``-``


@dataclass(frozen=True)
class Saved:
    """Un adjunto ya en disco."""

    path: Path
    name: str
    mime: str
    new_directory: bool = False
    """``True`` si la petición que lo guardó creó la carpeta del chat."""


def _root(workspace: str) -> Path | None:
    """``<workspace>/gateway/efimeras`` resuelta, o ``None`` si el agente no tiene workspace."""
    if not workspace or not workspace.strip():
        return None
    return Path(workspace).expanduser().resolve() / "gateway" / "efimeras"


def _roots(workspaces: Iterable[str]) -> list[Path]:
    """Las raíces distintas (varios agentes pueden compartir workspace)."""
    views: dict[Path, None] = {}
    for ws in workspaces:
        root = _root(ws)
        if root is not None:
            views[root] = None
    return list(views)


def _path_with_links(root: Path) -> bool:
    """``True`` si algún componente entre el workspace y la carpeta del chat es un symlink.

    ``raiz`` es ``<workspace>/gateway/efimeras`` y el workspace ya viene resuelto: quedan
    ``gateway`` y ``efimeras``. Un ``gateway`` enlazado haría pasar por propia una carpeta
    de otro sitio (su ``resolve()`` coincidiría con el de la raíz).
    """
    return root.is_symlink() or root.parent.is_symlink()


def _deletable(root: Path, child: Path) -> bool:
    """La compuerta del ``rmtree``: nunca se borra una ruta que no pasa todo esto."""
    if not EPH_ID.match(child.name):
        return False
    if child.parent != root or _path_with_links(root) or child.is_symlink():
        return False
    try:
        return child.is_dir() and child.resolve().parent == root.resolve()
    except OSError:
        return False


def _owner(directory: Path) -> str | None:
    try:
        return (directory / OWNER).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _last_touch(directory: Path) -> float:
    """El mtime más reciente de la carpeta y de lo que contiene (se escribe plano)."""
    last = directory.lstat().st_mtime
    with os.scandir(directory) as it:
        for entry in it:
            try:
                last = max(last, entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
    return last


def _write(root: Path, eph_id: str, user_id: str, name: str, mime: str, data: bytes) -> Saved:
    if _path_with_links(root):
        raise ErrorApi(422, "adjuntos_no_disponibles", "Este agente no admite adjuntos temporales.")
    directory = root / eph_id
    new = False
    if directory.is_symlink():
        raise ErrorApi(409, "eph_id_en_uso", "Ese identificador de conversación no está libre.")
    if directory.exists():
        if _owner(directory) != user_id:
            raise ErrorApi(409, "eph_id_en_uso", "Ese identificador de conversación no está libre.")
    else:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        new = True
        if not (directory / OWNER).exists():
            (directory / OWNER).write_text(user_id, encoding="utf-8")
    ext = _extension(name, mime)
    base = name if name.lower().endswith(f".{ext}") else f"{name}.{ext}"
    target = directory / f"{secrets.token_hex(4)}-{_bound(base, ext)}"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(data)
    return Saved(target, name, mime, new)


def _bound(base: str, ext: str) -> str:
    """``base`` (que termina en ``.ext``) recortada para que, con el prefijo, el nombre en
    disco no pase de ``NAME_MAX_BYTES`` bytes; la extensión se conserva."""
    budget = NAME_MAX_BYTES - _PREFIX_BYTES
    if len(base.encode("utf-8")) <= budget:
        return base
    suffix = f".{ext}" if base.lower().endswith(f".{ext}") else ""
    trunk = base[: len(base) - len(suffix)]
    quota = max(budget - len(suffix.encode("utf-8")), 1)
    trimmed = trunk.encode("utf-8")[:quota].decode("utf-8", errors="ignore")
    return f"{trimmed or 'f'}{suffix}"


class EphemeralStore:
    """Guarda, borra y barre las carpetas efímeras."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.time

    async def save(
        self,
        *,
        workspace: str,
        user_id: str,
        eph_id: str,
        name: str | None,
        mime: str | None,
        data: bytes,
    ) -> Saved:
        """Guarda un adjunto del chat ``eph_id``.

        Raises:
            ErrorApi: 422 si el agente no tiene workspace; 409 si la carpeta es de otro
                usuario (o un symlink).
        """
        root = _root(workspace)
        if root is None or not EPH_ID.match(eph_id):
            raise ErrorApi(
                422, "adjuntos_no_disponibles", "Este agente no admite adjuntos temporales."
            )
        clean = safe_name(name)
        kind = safe_mime(mime, clean)
        return await asyncio.to_thread(_write, root, eph_id, user_id, clean, kind, data)

    def references(self, workspace: str, eph_id: str) -> dict[str, str]:
        """``ruta → file:<nombre en disco>`` de los adjuntos del chat ``eph_id``.

        Un adjunto efímero no tiene ``file_id`` ni se descarga: lo único que lo identifica es
        su nombre en disco (único: lleva un prefijo aleatorio). Es lo que sale hacia la app
        en lugar de la ruta del servidor. Sin carpeta o sin workspace, no hay nada.
        """
        root = _root(workspace)
        if root is None or not EPH_ID.match(eph_id):
            return {}
        try:
            return {
                str(p): f"file:{p.name}"
                for p in (root / eph_id).iterdir()
                if p.name != OWNER and p.is_file()
            }
        except OSError:
            return {}

    async def delete(self, workspaces: Iterable[str], eph_id: str, user_id: str) -> bool:
        """Borra la carpeta de ``eph_id`` si es de ``usuario_id``; ``False`` si no hay nada
        suyo que borrar (desconocida o ajena: indistinguibles a propósito)."""
        if not EPH_ID.match(eph_id):
            return False
        return await asyncio.to_thread(self._delete, _roots(workspaces), eph_id, user_id)

    @staticmethod
    def _delete(roots: list[Path], eph_id: str, user_id: str) -> bool:
        deletion = False
        for root in roots:
            directory = root / eph_id
            if not _deletable(root, directory) or _owner(directory) != user_id:
                continue
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                # Solo la clase: el texto del SO lleva rutas, y no se devuelve al cliente.
                logger.error(
                    "Gateway: no se pudo borrar la carpeta efímera de un chat (%s)",
                    type(exc).__name__,
                )
                raise ErrorApi(
                    500, "borrado_fallido", "No se pudo borrar la conversación efímera."
                ) from None
            deletion = True
        return deletion

    def discard(self, saved: Iterable[Saved]) -> None:
        """Deshace lo que UNA petición guardó (síncrono: corre también al cancelarse).

        Borra sus ficheros y, si la petición creó la carpeta y quedó vacía, la carpeta (por
        la misma compuerta que cualquier borrado). Nunca propaga: es limpieza.
        """
        items = list(saved)
        for g in items:
            try:
                g.path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "Gateway: no se pudo descartar un adjunto efímero (%s)", type(exc).__name__
                )
        for directory in {g.path.parent for g in items if g.new_directory}:
            try:
                rest = {p.name for p in directory.iterdir()}
                if rest <= {OWNER} and _deletable(directory.parent, directory):
                    shutil.rmtree(directory)
            except OSError as exc:
                logger.warning(
                    "Gateway: no se pudo descartar una carpeta efímera (%s)", type(exc).__name__
                )

    async def sweep(self, workspaces: Iterable[str], ttl_hours: float) -> int:
        """Borra las carpetas sin tocar desde hace más de ``ttl_hours``; devuelve cuántas."""
        return await asyncio.to_thread(self._sweep, _roots(workspaces), ttl_hours)

    def _sweep(self, roots: list[Path], ttl_hours: float) -> int:
        limit = self._clock() - ttl_hours * 3600
        deleted = 0
        for root in roots:
            if not root.is_dir() or root.is_symlink():
                continue
            try:
                children = list(root.iterdir())
            except OSError:
                logger.warning("Gateway: no se pudo listar la raíz de adjuntos efímeros")
                continue
            for child in children:
                try:
                    if not _deletable(root, child) or _last_touch(child) >= limit:
                        continue
                    shutil.rmtree(child)
                    deleted += 1
                except OSError:
                    logger.warning("Gateway: no se pudo borrar una carpeta efímera vencida")
        if deleted:
            logger.info("Gateway: %d carpeta(s) de adjuntos efímeros vencidas borradas", deleted)
        return deleted

    async def sweep_loop(
        self,
        workspaces: Iterable[str],
        ttl_hours: float,
        every_seconds: float = SWEEP_EVERY_SECONDS,
    ) -> None:
        """Barre al arrancar y luego periódicamente, hasta que lo cancelen."""
        items = list(workspaces)
        while True:
            try:
                await self.sweep(items, ttl_hours)
            except Exception:  # noqa: BLE001 — un barrido fallido no tumba la tarea de fondo
                logger.exception("Gateway: falló el barrido de adjuntos efímeros")
            await asyncio.sleep(every_seconds)
