"""Empaquetador de artifacts: una carpeta del workspace → un ``.iart`` (ZIP) a su lado.

Función pura sobre el filesystem, sin canal ni turno: la usa ``send_artifact`` antes de
entregar. ``<workspace>/artifacts/<slug>/`` se empaqueta en
``<workspace>/artifacts/<slug>.iart``, que se sobrescribe en cada envío; la carpeta fuente
se conserva para poder editarla y reenviarla.

Reglas (cada una con un error accionable para el modelo, nunca un default silencioso):

- la carpeta se resuelve con la contención ``strict`` del workspace SIEMPRE, sea cual sea
  la del agente: la tool escribe el ``.iart`` junto a la carpeta, y esa escritura no puede
  caer fuera del workspace;
- la raíz del workspace no vale (el ``.iart`` quedaría fuera);
- ni la carpeta ni nada de su interior puede ser un enlace simbólico (un enlace metería en
  el ZIP ficheros de fuera de la carpeta);
- ``index.html`` tiene que estar en la raíz de la carpeta;
- topes de número de ficheros y de peso total sin comprimir.

El ZIP es determinista (entradas ordenadas, fecha y permisos fijos): el mismo contenido da
los mismos bytes, y el almacén por sha256 del gateway lo deduplica.
"""

from __future__ import annotations

import os
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from inaki.shared.artifact import ARTIFACT_ENTRY_POINT, ARTIFACT_EXTENSION
from inaki.shared.path_resolution import WorkspaceEscapeError, resolve_path

MAX_ARTIFACT_FILES = 500
"""Ficheros máximos dentro de un artifact: una página con sus assets, no un árbol entero."""

MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
"""Peso total máximo SIN comprimir. El ``.iart`` resultante, además, tiene que caber en el
tope del canal (lo aplica la entrega, igual que en ``send_file``)."""

_FIXED_DATE = (1980, 1, 1, 0, 0, 0)
"""La fecha más baja que admite ZIP: con fecha fija, el mismo contenido da los mismos bytes."""
_FILE_MODE = 0o644 << 16
_MB = 1024 * 1024


class ArtifactError(ValueError):
    """La carpeta no se puede empaquetar; el mensaje dice qué arreglar."""


@dataclass(frozen=True)
class PackedArtifact:
    path: Path
    """El ``.iart`` escrito, junto a la carpeta."""
    files: int
    """Ficheros empaquetados."""


def pack_artifact(
    raw_path: str,
    workspace: Path,
    *,
    max_files: int = MAX_ARTIFACT_FILES,
    max_total_bytes: int = MAX_ARTIFACT_BYTES,
) -> PackedArtifact:
    """Empaqueta la carpeta ``raw_path`` (relativa al workspace o absoluta dentro de él).

    Raises:
        ArtifactError: la carpeta no cumple alguna regla del formato (ver el módulo).
    """
    folder = _resolve_folder(raw_path, workspace)
    entries = _collect(folder, max_files)

    names = [name for name, _, _ in entries]
    if ARTIFACT_ENTRY_POINT not in names:
        nested = next((n for n in names if n.endswith("/" + ARTIFACT_ENTRY_POINT)), None)
        hint = f" Hay uno en '{nested}': movelo a la raíz." if nested else ""
        raise ArtifactError(
            f"falta '{ARTIFACT_ENTRY_POINT}' en la raíz de la carpeta '{folder}': es el "
            f"fichero que abre la app.{hint}"
        )

    total = sum(size for _, _, size in entries)
    if total > max_total_bytes:
        heaviest, _, heaviest_size = max(entries, key=lambda e: e[2])
        raise ArtifactError(
            f"la carpeta '{folder}' pesa {total / _MB:.1f} MB sin comprimir y el tope es "
            f"{max_total_bytes / _MB:g} MB. El fichero más pesado es '{heaviest}' "
            f"({heaviest_size / _MB:.1f} MB). No se envió nada."
        )

    output = folder.with_name(folder.name + ARTIFACT_EXTENSION)
    _write_zip(output, entries)
    return PackedArtifact(path=output, files=len(entries))


def _resolve_folder(raw_path: str, workspace: Path) -> Path:
    raw = (raw_path or "").strip()
    if not raw:
        raise ArtifactError("'path' es requerido: la carpeta del artifact bajo el workspace.")

    given = Path(raw).expanduser()
    if not given.is_absolute():
        given = workspace / given
    if given.is_symlink():
        raise ArtifactError(f"'{raw}' es un enlace simbólico: pasá la carpeta real del artifact.")

    try:
        folder = resolve_path(raw, workspace, "strict")
    except WorkspaceEscapeError as exc:
        raise ArtifactError(f"{exc}. El artifact tiene que estar dentro del workspace.") from exc

    if folder == workspace.resolve():
        raise ArtifactError(
            "la carpeta del artifact no puede ser la raíz del workspace: creala en "
            "'artifacts/<nombre>/' (el .iart se escribe junto a ella)."
        )
    if not folder.exists():
        raise ArtifactError(f"la carpeta '{folder}' no existe.")
    if not folder.is_dir():
        raise ArtifactError(
            f"'{folder}' no es una carpeta: send_artifact empaqueta una carpeta con "
            f"'{ARTIFACT_ENTRY_POINT}' en la raíz."
        )
    return folder


def _collect(folder: Path, max_files: int) -> list[tuple[str, Path, int]]:
    """``(nombre en el ZIP, path, tamaño)`` de cada fichero, ordenado por nombre.

    Sin seguir enlaces: un enlace simbólico (a fichero o a carpeta) o un fichero especial
    aborta con su nombre.
    """
    entries: list[tuple[str, Path, int]] = []
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        base = Path(dirpath)
        for name in sorted(dirnames + filenames):
            path = base / name
            relative = path.relative_to(folder).as_posix()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ArtifactError(
                    f"'{relative}' es un enlace simbólico: copiá el fichero dentro de la "
                    "carpeta del artifact en lugar de enlazarlo."
                )
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ArtifactError(f"'{relative}' no es un fichero normal: sacalo de la carpeta.")
            entries.append((relative, path, info.st_size))
            if len(entries) > max_files:
                raise ArtifactError(
                    f"la carpeta '{folder}' tiene más de {max_files} ficheros: un artifact es "
                    "una página con sus assets. Quitá lo que no use la página."
                )
    entries.sort(key=lambda e: e[0])
    return entries


def _write_zip(output: Path, entries: list[tuple[str, Path, int]]) -> None:
    """Escribe el ZIP en un temporal junto a ``output`` y lo cambia de sitio de un golpe.

    ``os.replace`` reemplaza la entrada del directorio: si ``output`` fuera un enlace, se
    pisa el enlace, no el fichero al que apunta.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=output.parent)
    tmp = Path(tmp_name)
    try:
        with (
            os.fdopen(fd, "wb") as raw,
            zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf,
        ):
            for name, path, _ in entries:
                info = zipfile.ZipInfo(name, date_time=_FIXED_DATE)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = _FILE_MODE
                with path.open("rb") as src, zf.open(info, "w") as dst:
                    while chunk := src.read(_MB):
                        dst.write(chunk)
        os.replace(tmp, output)
    except IsADirectoryError as exc:
        tmp.unlink(missing_ok=True)
        raise ArtifactError(
            f"'{output}' es una carpeta: no puedo escribir el artifact ahí. Renombrala."
        ) from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
