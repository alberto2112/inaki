"""Qué operaciones de ``memory``, ``scheduler`` y ``delegate`` dejan rastro (spec S5).

En un turno efímero el kernel las rechaza: escribir memoria, agendar y delegar en
background dejan algo fuera de una conversación que no se guarda. Leer no.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from inaki.tools.registry import ToolRegistry


def _memory_tool(capture_enabled: bool = True):
    from inaki.kernel.domain.agent_settings import CaptureSettings
    from inaki.memory.tools.memory_tool import MemoryTool

    return MemoryTool(
        memory=AsyncMock(),
        embedder=AsyncMock(),
        agent_id="a",
        get_identidad=MagicMock(return_value=None),
        digest=AsyncMock(),
        capture=CaptureSettings(enabled=capture_enabled),
    )


def test_memory_escribir_deja_rastro_y_leer_no():
    tool = _memory_tool()
    for op in ("create", "update", "delete"):
        assert tool.leaves_trace({"operation": op}) is True, op
    for op in ("search", "list"):
        assert tool.leaves_trace({"operation": op}) is False, op


def test_memory_sin_capture_se_registra_igual():
    """Sin ``capture`` no existe ``create`` en el enum: la declaración no puede nombrarla."""
    tool = _memory_tool(capture_enabled=False)
    ToolRegistry(AsyncMock()).register(tool)
    assert tool.leaves_trace({"operation": "update"}) is True


def test_scheduler_escribir_o_correr_deja_rastro_y_consultar_no():
    from inaki.scheduler.tools.scheduler_tool import SchedulerTool

    tool = SchedulerTool(
        schedule_task_uc=AsyncMock(),
        manual_runner=AsyncMock(),
        agent_id="a",
        user_timezone="UTC",
        get_channel_context=MagicMock(return_value=None),
    )
    ToolRegistry(AsyncMock()).register(tool)
    for op in ("create", "update", "delete", "enable", "disable", "run"):
        assert tool.leaves_trace({"operation": op}) is True, op
    for op in ("list", "get", "logs", "log_get"):
        assert tool.leaves_trace({"operation": op}) is False, op


def test_delegate_deja_rastro_en_todos_sus_modos():
    """Incluido ``wait=True``: el hijo sync usa las tools del padre y su loop no sabe
    que el turno es efímero (agujero que encontró el verificador de T4)."""
    from inaki.agents.delegation.delegate_tool import DelegateTool

    tool = DelegateTool.__new__(DelegateTool)
    assert tool.leaves_trace({"agent_id": "x", "task": "t"}) is True  # default: background
    assert tool.leaves_trace({"agent_id": "x", "task": "t", "wait": False}) is True
    assert tool.leaves_trace({"resume": "bg-3", "task": "t"}) is True
    assert tool.leaves_trace({"agent_id": "x", "task": "t", "wait": True}) is True
