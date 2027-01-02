"""Resolución de paths de filesystem para las tools, con guard de contención al workspace."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

ContainmentMode = Literal["strict", "warn", "off"]

PathResolver = Callable[[str], Path]
"""Del path que mandó el LLM al path real, o ``WorkspaceEscapeError``."""


class WorkspaceEscapeError(Exception):
    """Raised when a resolved path escapes the workspace root under strict containment."""


def resolve_path(
    file_path: str,
    workspace: Path,
    containment: ContainmentMode = "strict",
) -> Path:
    """
    Resuelve un path del LLM contra el workspace del agente.

    - Expande `~` al home del usuario.
    - Paths absolutos se resuelven tal cual (canonical form).
    - Paths relativos se resuelven contra `workspace`, NO contra el cwd del proceso.

    Containment guard (aplicado a paths absolutos y a escapes via `..`):
      - "strict" → levanta WorkspaceEscapeError si el path sale del workspace.
      - "warn"   → loggea warning y permite el acceso.
      - "off"    → sin check.
    """
    expanded = Path(file_path).expanduser()
    if expanded.is_absolute():
        resolved = expanded.resolve()
    else:
        resolved = (workspace / expanded).resolve()

    if containment == "off":
        return resolved

    workspace_root = workspace.resolve()
    try:
        resolved.relative_to(workspace_root)
    except ValueError:
        if containment == "strict":
            raise WorkspaceEscapeError(f"Path '{resolved}' escapa del workspace '{workspace_root}'")
        logger.warning(
            "Path '%s' fuera del workspace '%s' (containment=warn, permitido)",
            resolved,
            workspace_root,
        )

    return resolved


def resolve_attachment_paths(
    filename_raw: object,
    content_type: str,
    workspace: Path,
    containment: ContainmentMode = "strict",
) -> list[Path]:
    """
    Resuelve el argumento ``filename`` de una tool que adjunta ficheros a un chat.

    ``content_type="album"`` exige una lista no vacía de paths; cualquier otro tipo, un
    único path (string). Cada path se resuelve con :func:`resolve_path` (contención al
    workspace incluida) y debe existir.

    Raises:
        ValueError: ``filename`` con la forma equivocada para ``content_type`` o vacío.
        WorkspaceEscapeError: un path sale del workspace bajo contención ``strict``.
        FileNotFoundError: un path resuelto no existe.
    """
    if content_type == "album":
        if not isinstance(filename_raw, list) or not filename_raw:
            raise ValueError(
                "para content_type='album', 'filename' debe ser una lista no vacía de paths."
            )
        paths_str = [str(p).strip() for p in filename_raw]
        if any(not p for p in paths_str):
            raise ValueError("la lista de filenames contiene un path vacío.")
    else:
        if isinstance(filename_raw, list):
            raise ValueError(
                f"para content_type={content_type!r}, 'filename' debe ser un único path "
                f"(string), no una lista."
            )
        single = str(filename_raw or "").strip()
        if not single:
            raise ValueError("'filename' es requerido y no puede ser vacío.")
        paths_str = [single]

    resolved_paths: list[Path] = []
    for raw in paths_str:
        resolved = resolve_path(raw, workspace, containment)
        if not resolved.exists():
            raise FileNotFoundError(f"archivo no encontrado: {resolved}")
        resolved_paths.append(resolved)
    return resolved_paths
