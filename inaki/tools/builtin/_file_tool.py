"""Base de las cuatro tools de ficheros: cómo se resuelve un path."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from inaki.kernel.ports.tool_port import ITool
from inaki.shared.path_resolution import ContainmentMode, PathResolver, resolve_path


class FileTool(ITool):
    """Resuelve los paths contra un workspace o, si se le da, con su propio ``resolver``."""

    def __init__(
        self,
        workspace: Path,
        containment: ContainmentMode = "strict",
        *,
        resolver: PathResolver | None = None,
    ) -> None:
        self._resolve = resolver or partial(
            resolve_path, workspace=workspace, containment=containment
        )
