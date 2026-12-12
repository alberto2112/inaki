"""Tabla de despacho de la tool ``scheduler``: nombre de operación → clase.

Agregar una operación es agregar una entrada acá y un objeto en su módulo; la
fachada no cambia. El orden es el que ve el LLM en los mensajes de error.
"""

from inaki.scheduler.tools.operations._base import Operation
from inaki.scheduler.tools.operations.update import Update
from inaki.scheduler.tools.operations.query import List, Get
from inaki.scheduler.tools.operations.run import Run
from inaki.scheduler.tools.operations.create import Create
from inaki.scheduler.tools.operations.status import Delete, Disable, Enable
from inaki.scheduler.tools.operations.logs import ListLogs, GetLog

OPERATIONS: dict[str, type[Operation]] = {
    "create": Create,
    "list": List,
    "get": Get,
    "update": Update,
    "delete": Delete,
    "enable": Enable,
    "disable": Disable,
    "run": Run,
    "logs": ListLogs,
    "log_get": GetLog,
}

__all__ = ["OPERATIONS", "Operation"]
