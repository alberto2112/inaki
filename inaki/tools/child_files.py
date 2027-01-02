"""Qué ficheros alcanza el hijo de una delegación con sus tools de ficheros."""

from __future__ import annotations

from pathlib import Path

from inaki.kernel.domain.background_task import ChildReach
from inaki.shared.path_resolution import (
    ContainmentMode,
    PathResolver,
    WorkspaceEscapeError,
    resolve_path,
)


def child_path_resolver(
    reach: ChildReach, *, parent_workspace: Path, containment: ContainmentMode
) -> PathResolver:
    """Resuelve desde el directorio del hijo; afuera, solo lo que el padre le prestó.

    Su directorio es SIEMPRE ``strict``: la ``containment`` del padre no lo afloja. Con el
    workspace prestado el techo es el del padre, con su misma ``containment``, nunca más.
    """
    workdir = Path(reach.workdir)

    def resolve(file_path: str) -> Path:
        try:
            return resolve_path(file_path, workdir, "strict")
        except WorkspaceEscapeError as exc:
            if not reach.parent_workspace:
                raise WorkspaceEscapeError(
                    f"'{file_path}' is outside your working directory '{workdir}'. You have no "
                    "access to the workspace of the agent that delegated this task, so other "
                    "paths there will fail too. If you need it, end with needs_input asking for "
                    "the file or for access, or say in your result what you could not do."
                ) from exc
        # Relativo = desde SU directorio también aquí: ``../x`` no cambia de base por el permiso.
        return resolve_path(
            str(workdir / Path(file_path).expanduser()), parent_workspace, containment
        )

    return resolve
