"""GestorDeWorkdirs — directorios de trabajo propios de las delegaciones en background.

Cada delegación tiene SIEMPRE el suyo (constante de diseño, no config):
un directorio ``<workspace del caller>/dwss/<8 chars a-z0-9>`` donde el hijo deja lo que
produce (y donde se copian los ``input_files`` ANTES de encolar). Este módulo es el ÚNICO
dueño del ciclo de vida de esos directorios: crearlos, borrarlos, barrer los huérfanos y
describirlos para ``inspect``.

Decisiones (ver ``bg-delegation-transcript``, delta de workdir):

- La ruta que se persiste en la fila es ABSOLUTA. Un cambio de ``workspace.path`` o un
  caller borrado no deja dirs inborrables ni hace que ``inspect`` mire el lugar equivocado.
  A cambio, el borrado confía en un path leído de disco: por eso pasa SIEMPRE por la
  compuerta de ``_rejection_reason`` (absoluta, sin ``..``, ``parent.name == "dwss"``,
  nombre ``^[a-z0-9]{8}$``, ni la ruta ni su padre son symlink) antes de tocar nada con ``rmtree``.
- ``delete`` NUNCA lanza: un directorio que no se pudo borrar es un ERROR en el log, no un
  arranque caído.
- Las tools de ficheros del hijo están encerradas ahí (``inaki/tools/child_files.py``), salvo
  que el padre le preste su workspace. El resto de sus tools, ``shell_exec`` incluida, NO: para
  ellas la contención es solo la instrucción del prompt (``instruction_for_child``).

El módulo solo conoce stdlib, ``inaki.shared`` y el dominio del kernel: ``agents`` no importa
``inaki.tools`` ni ``inaki.config``.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import string
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from inaki.kernel.domain.background_task import (
    InputFilesRejected,
    WorkdirEntry,
    WorkdirState,
    WorkdirUnavailable,
)
from inaki.shared.path_resolution import WorkspaceEscapeError, resolve_path

logger = logging.getLogger(__name__)

# Subdirectorio del workspace que agrupa los workdirs, y forma estricta del nombre de cada uno.
SUBDIR = "dwss"
NAME_RE = re.compile(r"^[a-z0-9]{8}$")
_ALPHABET = string.ascii_lowercase + string.digits
_NAME_LENGTH = 8

# Intentos de crear un nombre libre antes de rendirse (con 36^8 nombres, agotarlos significa
# que algo anda mal en el disco, no mala suerte).
MAX_ATTEMPTS = 5

# Tope del listado superficial de ``describe`` (el total real se informa aparte).
MAX_ENTRIES = 20

# Topes de ``input_files``: la copia DUPLICA bytes en la SD de la Pi y vive lo que vive la
# task. Para algo más grande está ``delegate(grant_parent_workspace=true)``.
MAX_INPUT_FILES = 20
MAX_INPUT_BYTES = 50 * 1024 * 1024
_MIB = 1024 * 1024

NOTE_NONEXISTENT = "workdir no longer exists"
NOTE_UNEXPECTED_PATH = "unexpected workdir path; not listed"


# ---------------------------------------------------------------------------
# Helpers puros
# ---------------------------------------------------------------------------


def _random_name() -> str:
    """Nombre de 8 caracteres ``[a-z0-9]`` con ``secrets`` (no predecible por el hijo)."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(_NAME_LENGTH))


def _rejection_reason(dir_path: Path) -> str | None:
    """Compuerta de seguridad previa a cualquier borrado o listado. ``None`` = pasa.

    Se evalúa sobre la ruta TAL CUAL está guardada, sin resolver: resolver un symlink
    escondería justo lo que la compuerta busca.
    """
    if not dir_path.is_absolute():
        return "la ruta no es absoluta"
    # ``Path`` no normaliza ``..``: ``/ws/x/../../etc/dwss/abcd1234`` pasaría los chequeos de
    # nombre y apuntaría a otro sitio. Como la ruta se evalúa tal cual, se rechaza.
    if ".." in dir_path.parts:
        return "contiene '..' (la ruta no se normaliza)"
    if dir_path.parent.name != SUBDIR:
        return f"su directorio padre no es '{SUBDIR}'"
    if not NAME_RE.fullmatch(dir_path.name):
        return "el nombre no cumple ^[a-z0-9]{8}$"
    if dir_path.is_symlink():
        return "es un symlink (no se sigue)"
    # ``<ws>/dwss`` symlink a ``/`` haría que ``<ws>/dwss/abcd1234`` sea, en realidad,
    # ``/abcd1234``: ``ruta.is_symlink()`` no lo ve porque el enlace es el PADRE.
    if dir_path.parent.is_symlink():
        return f"su directorio padre '{SUBDIR}' es un symlink (no se sigue)"
    return None


def relative_path(dir_path: str) -> str:
    """``/…/dwss/x7k2p9qa`` → ``dwss/x7k2p9qa/`` (la forma que ven el padre y el hijo)."""
    return f"{SUBDIR}/{Path(dir_path).name}/"


def reach_for_child(dir_path: str, parent_workspace: Path | None) -> str:
    """Dónde trabaja el hijo y qué alcanza, en inglés (lo lee el LLM).

    ``parent_workspace``: la raíz que le prestó el padre, o ``None`` si no le prestó nada.
    """
    if parent_workspace is None:
        limit = (
            "Your file tools only reach this directory. Do not look for a way around it: if the "
            "task needs something else from the workspace of the agent that delegated to you, "
            "ask for it with needs_input or say so in your result."
        )
    else:
        limit = (
            f"You may also read and modify the workspace of the agent that delegated to you, "
            f"`{parent_workspace}`: use absolute paths for it. Only change there what the task "
            "asks for."
        )
    return (
        f"\n\n---\nWorking directory for this task: `{dir_path}`. Relative paths in your file "
        "tools (read_file, write_file, patch_file, edit_file) start there. "
        f"{limit} "
        "Shell commands and every other tool do not start in it: give them absolute paths."
    )


def instruction_for_child(
    dir_path: str, input_files: Iterable[str], parent_workspace: Path | None = None
) -> str:
    """Lo que se agrega al prompt de tarea del hijo: su alcance, qué entregar y sus insumos."""
    text = (
        f"{reach_for_child(dir_path, parent_workspace)} "
        "Create every file you produce in your working directory and list those files in your "
        "result."
    )
    inputs = list(input_files)
    if inputs:
        text += (
            f"\nInput files provided for this task: {', '.join(inputs)} "
            "(in your working directory)."
        )
    return text


@dataclass(frozen=True)
class PreparedWorkdir:
    """Workdir ya creado con sus insumos copiados: ``ruta`` absoluta y basenames en orden."""

    dir_path: Path
    input_files: list[str]


# ---------------------------------------------------------------------------
# Gestor
# ---------------------------------------------------------------------------


class WorkdirManager:
    """Ciclo de vida de los workdirs de las delegaciones en background.

    Args:
        workspaces: ``caller_id`` → raíz (``workspace.path`` efectivo) de CADA agente que
            puede delegar. El barrido recorre todas esas raíces.

    Lo reparte el composition root al ensamblar; es estático porque ``/reload`` y
    ``config set`` reensamblan.
    """

    def __init__(self, workspaces: Mapping[str, Path]) -> None:
        self._workspaces = {aid: Path(root) for aid, root in workspaces.items()}

    def workspace_of(self, caller_id: str) -> Path | None:
        """Raíz del workspace del caller; ``None`` si no está entre los que pueden delegar."""
        root = self._workspaces.get(caller_id)
        return root.resolve() if root is not None else None

    def _root(self, caller_id: str) -> Path:
        root = self.workspace_of(caller_id)
        if root is None:
            raise WorkdirUnavailable()
        return root

    # -- crear ---------------------------------------------------------------

    def create(self, caller_id: str) -> Path:
        """Crea ``<raíz>/dwss/<nombre>`` y devuelve su ruta absoluta.

        Lanza ``WorkdirUnavailable`` si no se pudo crear (``dwss`` no escribible o symlink,
        nombres agotados, caller sin workspace), y loguea el motivo: la delegación no arranca.
        """
        base = self._root(caller_id) / SUBDIR
        try:
            return self._create_in(base)
        except OSError as exc:
            logger.error(
                "background task workdir unavailable: no se pudo crear el directorio de "
                "trabajo de '%s' (%s: %s); la delegación NO se encola",
                caller_id,
                type(exc).__name__,
                exc,
            )
            raise WorkdirUnavailable(str(base)) from exc

    @staticmethod
    def _create_in(base: Path) -> Path:
        if base.is_symlink():
            raise OSError(f"'{base}' es un symlink; no se crean workdirs ahí")
        base.mkdir(parents=True, exist_ok=True)
        for _ in range(MAX_ATTEMPTS):
            dir_path = base / _random_name()
            try:
                dir_path.mkdir(exist_ok=False)
            except FileExistsError:
                continue  # colisión: otro nombre; el existente queda intacto
            return dir_path
        raise OSError(f"sin nombre libre en '{base}' tras {MAX_ATTEMPTS} intentos")

    # -- preparar (input_files) ----------------------------------------------

    def prepare(self, caller_id: str, input_files: Sequence[str]) -> PreparedWorkdir:
        """Valida los insumos, crea el workdir y los COPIA ahí, o lanza sin dejar nada.

        Orden (W12): validar TODO → crear → copiar. Así los errores comunes no crean nada
        y el rollback solo cubre fallos de disco o carreras (un fichero que desaparece entre
        validar y copiar). Cualquier fallo posterior a crear borra el workdir por la
        compuerta de ``delete``. Los originales jamás se modifican.

        La contención al workspace del caller es SIEMPRE estricta, sea cual sea
        ``workspace.containment``: esto es una copia masiva sin revisión a un directorio que
        lee otro agente; con ``off`` una inyección podría hacer copiar, p. ej., la config con
        credenciales. Es síncrono (E/S de hasta 50 MiB): quien lo llama desde el event loop
        debería moverlo a un hilo.

        Raises:
            InputFilesRejected: con un ``reason`` estable (ver ``InputFilesRejection``).
            WorkdirUnavailable: no se pudo crear el directorio.
        """
        sources = self._validate(caller_id, input_files)
        target = self.create(caller_id)

        try:
            for requested_item, source in zip(input_files, sources, strict=True):
                try:
                    shutil.copy2(source, target / source.name)
                except OSError as exc:
                    raise InputFilesRejected("input_file_copy_failed", requested_item) from exc
        except BaseException:
            self._delete("(rollback de input_files)", str(target))
            raise
        return PreparedWorkdir(dir_path=target, input_files=[o.name for o in sources])

    def _validate(self, caller_id: str, input_files: Sequence[str]) -> list[Path]:
        """Resuelve y valida cada insumo. Devuelve las rutas reales, en el orden pedido."""
        root = self._root(caller_id)
        sources: list[Path] = []
        names: set[str] = set()
        total_bytes = 0
        for requested_item in input_files:
            try:
                resolved = resolve_path(requested_item, root, "strict")
                exists = resolved.exists()
                is_file = exists and resolved.is_file()
                size = resolved.stat().st_size if is_file else 0
            except WorkspaceEscapeError as exc:
                raise InputFilesRejected("input_file_outside_workspace", requested_item) from exc
            except (OSError, RuntimeError) as exc:
                raise InputFilesRejected("input_file_not_found", requested_item) from exc
            if not exists:
                raise InputFilesRejected("input_file_not_found", requested_item)
            if not is_file:
                raise InputFilesRejected("input_file_not_a_file", requested_item)
            if resolved.name.casefold() in names:
                raise InputFilesRejected("input_file_name_collision", resolved.name)
            names.add(resolved.name.casefold())
            total_bytes += size
            sources.append(resolved)
        if len(sources) > MAX_INPUT_FILES:
            raise InputFilesRejected(
                "input_files_too_many",
                message=f"Too many input files ({len(sources)} > {MAX_INPUT_FILES}).",
            )
        if total_bytes > MAX_INPUT_BYTES:
            raise InputFilesRejected(
                "input_files_too_large",
                message=(
                    f"Input files are too large ({total_bytes / _MIB:.1f} MiB > "
                    f"{MAX_INPUT_BYTES / _MIB:g} MiB)."
                ),
            )
        return sources

    # -- borrar --------------------------------------------------------------

    def delete(self, task_id: str, dir_path: str) -> None:
        """Borra el workdir ``ruta`` si pasa la compuerta. NUNCA lanza.

        Un directorio ya inexistente no es un error. Si la compuerta rechaza la ruta (p. ej.
        una fila con ``/home/pi/notas``) o ``rmtree`` falla, se loguea ERROR nombrando la
        ruta y NO se borra (o queda a medias): el arranque sigue.
        """
        self._delete(task_id, dir_path)

    def _delete(self, task_id: str, dir_path: str) -> bool:
        """Como ``delete`` pero informa si el directorio quedó borrado por esta llamada."""
        path = Path(dir_path)
        reason = _rejection_reason(path)
        if reason is not None:
            logger.error(
                "background task workdir: NO se borra '%s' (%s): %s", dir_path, task_id, reason
            )
            return False
        if not path.exists():
            return False
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            return False
        except Exception as exc:  # noqa: BLE001 — borrar no puede tumbar el arranque
            logger.error(
                "background task workdir: no se pudo borrar '%s' (%s): %s: %s",
                dir_path,
                task_id,
                type(exc).__name__,
                exc,
            )
            return False
        return True

    # -- barrer --------------------------------------------------------------

    def sweep(self, referenced: Collection[str], *, being_created: Collection[str] = ()) -> int:
        """Borra los workdirs sin fila bajo ``<raíz>/dwss/`` de cada raíz conocida.

        Solo toca entradas que son directorios reales con nombre ``^[a-z0-9]{8}$`` y cuya
        ruta no está en ``referenciados`` (filas) ni en ``being_created`` (workdir ya creado
        cuya fila todavía no existe). Todo lo demás (``dwss/mis-notas``) queda intacto.
        Devuelve cuántos borró. NUNCA lanza.
        """
        protected = set(referenced) | set(being_created)
        deleted_items = 0
        roots = {root.resolve() for root in self._workspaces.values()}
        for root in sorted(roots):
            base = root / SUBDIR
            if base.is_symlink():
                logger.error(
                    "background task workdir: '%s' es un symlink; no se barren huérfanos ahí",
                    base,
                )
                continue
            if not base.is_dir():
                continue
            try:
                entries = sorted(base.iterdir())
            except OSError as exc:
                logger.error(
                    "background task workdir: no se pudo listar '%s' para barrer huérfanos: %s: %s",
                    base,
                    type(exc).__name__,
                    exc,
                )
                continue
            for entry in entries:
                if not NAME_RE.fullmatch(entry.name):
                    continue
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if str(entry) in protected:
                    continue
                if self._delete("(huérfano)", str(entry)):
                    deleted_items += 1
        return deleted_items

    # -- describir -----------------------------------------------------------

    def describe(self, dir_path: str) -> WorkdirState:
        """Estado superficial del workdir para ``inspect`` (REQ-BGW-9). NUNCA lanza.

        Lista hasta ``MAX_ENTRIES`` entradas (nombre, tipo, tamaño) y cuenta el total.
        Si el directorio ya no existe lo dice; si la ruta no pasa la compuerta no la lista
        (es un path leído de disco: no se confía en él para listar tampoco).
        """
        path = Path(dir_path)
        if _rejection_reason(path) is not None:
            return WorkdirState(
                path=dir_path,
                relative_path=dir_path,
                exists=path.is_dir(),
                entries=[],
                entries_total=0,
                note=NOTE_UNEXPECTED_PATH,
            )
        relative = relative_path(dir_path)
        if not path.is_dir():
            return WorkdirState(
                path=dir_path,
                relative_path=relative,
                exists=False,
                entries=[],
                entries_total=0,
                note=NOTE_NONEXISTENT,
            )
        try:
            with os.scandir(path) as it:
                entries = sorted(it, key=lambda e: e.name)
            described = [self._entry(e) for e in entries[:MAX_ENTRIES]]
        except OSError as exc:
            return WorkdirState(
                path=dir_path,
                relative_path=relative,
                exists=True,
                entries=[],
                entries_total=0,
                note=f"could not list the directory ({type(exc).__name__})",
            )
        return WorkdirState(
            path=dir_path,
            relative_path=relative,
            exists=True,
            entries=described,
            entries_total=len(entries),
        )

    @staticmethod
    def _entry(entry: os.DirEntry[str]) -> WorkdirEntry:
        # Sin seguir symlinks: un enlace es "other", nunca el fichero o carpeta a la que apunta.
        if entry.is_symlink():
            return WorkdirEntry(name=entry.name, kind="other")
        if entry.is_dir(follow_symlinks=False):
            return WorkdirEntry(name=entry.name, kind="dir")
        if entry.is_file(follow_symlinks=False):
            return WorkdirEntry(
                name=entry.name,
                kind="file",
                size_bytes=entry.stat(follow_symlinks=False).st_size,
            )
        return WorkdirEntry(name=entry.name, kind="other")
