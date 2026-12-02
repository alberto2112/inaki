"""Error de la API con clase estable, compartido por la app y sus rutas."""

from __future__ import annotations

from typing import Any


class ErrorApi(Exception):
    """Error de la API con clase estable; el handler lo vuelve ``{error, detalle}``."""

    def __init__(
        self, status: int, error: str, detalle: str, extra: dict[str, Any] | None = None
    ) -> None:
        super().__init__(detalle)
        self.status = status
        self.error = error
        self.detalle = detalle
        self.extra = extra or {}
        """Campos que se SUMAN a la forma estable ``{error, detalle}`` (p. ej. ``pendientes``)."""
