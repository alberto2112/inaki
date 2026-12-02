"""Error de la API con clase estable, compartido por la app y sus rutas."""

from __future__ import annotations


class ErrorApi(Exception):
    """Error de la API con clase estable; el handler lo vuelve ``{error, detalle}``."""

    def __init__(self, status: int, error: str, detalle: str) -> None:
        super().__init__(detalle)
        self.status = status
        self.error = error
        self.detalle = detalle
