"""The rejection text of a privileged tool call made by a non-operator caller.

The executor (``IToolExecutor.execute``) returns it for every caller; the tool loop
uses the same text for its early rejection, so the LLM always reads the same message.
"""

from __future__ import annotations

PRIVILEGE_REJECTION = (
    "PRIVILEGIO — {objective} solo se ejecuta en un turno del operador. Este turno no "
    "es de operador: NO la vuelvas a llamar. Decile al usuario que ese cambio lo "
    "tiene que pedir el operador."
)


def operation_goal(tool_name: str, operation: str | None) -> str:
    """What the call tried to do: names the operation when the tool has one."""
    return (
        f"la operación '{operation}' de la tool '{tool_name}'"
        if operation
        else f"la tool '{tool_name}'"
    )


def privilege_rejection(tool_name: str, operation: str | None) -> str:
    """El rechazo de UNA llamada: nombra la operación si la hay (la tool puede estar
    parcialmente desbloqueada y el LLM tiene que saber qué parte no puede pedir)."""
    return PRIVILEGE_REJECTION.format(objective=operation_goal(tool_name, operation))
