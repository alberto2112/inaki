"""Contrato de una operación de la tool ``scheduler``."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from inaki.kernel.ports.tool_port import ToolResult
from inaki.scheduler.tools._context import Context


class Operation(ABC):
    """Una operación = un objeto chico con su validación y su salida.

    Recibe el ``Context`` (colaboradores de la tool) al construirse y los
    ``params`` crudos del LLM al ejecutar. Devuelve siempre un ``ToolResult``:
    los errores esperables (validación, tarea inexistente, guardrails del use
    case) salen como ``success=False`` con mensaje accionable; lo inesperado lo
    captura la fachada.
    """

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    @abstractmethod
    async def execute(self, params: dict[str, Any]) -> ToolResult: ...
