"""Las pasadas de cruce del ensamblador sobre un borrador, sin ensamblar el proceso.

``_Draft`` es privado del ensamblador; estos tests lo construyen con fakes
para probar cada ``_wire_*`` aislada: qué registra, con qué config, y qué
anota en el borrador para el runtime.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.app.assembly import (
    _Draft,
    _Registries,
    _wire_delegation,
    _wire_scheduler,
    _wire_send_file,
    _wire_telegram_tools,
    turn_context,
)
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.telegram.files.downloader import TelegramFileDownloader
from inaki.config import AgentConfig, AgentDelegationConfig
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.turn_tracer_port import NullTurnTracer
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.memory.wiring import MemoryJobs
from inaki.scheduler.tools.scheduler_tool import SchedulerTool
from inaki.shared.channel_context import (
    ChannelContext,
    TurnScope,
    reset_current_channel_context,
    reset_current_turn_scope,
    set_current_channel_context,
    set_current_turn_scope,
)
from inaki.shared.identity import IdentityScope
from inaki.tools.builtin.send_file import SendFileTool
from inaki.tools.registry import ToolRegistry
from tests.app.conftest import FakeEmbedder, FakeRegistry, agent_cfg, global_cfg


def draft(cfg: AgentConfig, *, tools: tuple[str, ...] = ("dummy_tool",)) -> _Draft:
    """Un agente en construcción con fakes: LLM, run_agent mockeado, tools dummy."""
    embedder = FakeEmbedder()
    llm = AsyncMock()
    registry = ToolRegistry(embedder=embedder)
    for name in tools:
        t = MagicMock()
        t.name = name
        t.description = f"Tool {name}"
        t.parameters_schema = {"type": "object", "properties": {}}
        registry.register(t)
    run_agent = MagicMock(spec=RunAgentUseCase)
    one_shot = RunAgentOneShotUseCase(
        llm=llm,
        tools=registry,
        settings=MagicMock(agent_id=cfg.id, system_prompt=cfg.system_prompt),
    )
    return _Draft(
        cfg=cfg,
        llm=llm,
        embedder=embedder,
        memory=AsyncMock(),
        history=AsyncMock(),
        skills=AsyncMock(),
        tools=registry,
        knowledge=MagicMock(),
        transcribe_audio=None,
        run_agent=run_agent,
        run_agent_one_shot=one_shot,
        conversation=ConversationHistory(AsyncMock(), cfg.id),
        jobs=MemoryJobs(None, None),
        scope_registry=MagicMock(),
        tracer=NullTurnTracer(),
        digest=MagicMock(),
        workspace=Path("workspace-falso"),
    )


def _harness(**overrides: object) -> Any:
    base: dict[str, object] = {
        "background_queue": MagicMock(),
        "scheduler": SimpleNamespace(use_case=MagicMock(), service=MagicMock()),
        "photos": None,
        "telegram_file_repo": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _section(b: _Draft) -> str | None:
    call = cast(MagicMock, b.run_agent).set_extra_system_sections
    return call.call_args[0][0][0] if call.called else None


# --- delegación ------------------------------------------------------------


def test_delegation_disabled_does_not_register_delegate_nor_section() -> None:
    b = draft(agent_cfg("worker"))
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("sub")])

    _wire_delegation(b, global_cfg(), registry, {"worker": b}, _harness())

    assert "delegate" not in b.tools._tools
    assert _section(b) is None
    assert isinstance(b.run_agent_one_shot, RunAgentOneShotUseCase)


def test_delegation_enabled_registers_delegate_with_budgets_caller() -> None:
    b = draft(
        agent_cfg(
            "coordinator",
            delegation=AgentDelegationConfig(
                enabled=True,
                allowed_targets=["specialist"],
                max_iterations_per_sub=7,
                timeout_seconds=30,
            ),
        )
    )
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("specialist")])
    harness = _harness()

    # El global dice otra cosa: manda el ``delegation`` del agente que delega.
    _wire_delegation(
        b, global_cfg(max_iterations_per_sub=99, timeout_seconds=999), registry, {}, harness
    )

    tool = cast(DelegateTool, b.tools._tools["delegate"])
    assert isinstance(tool, DelegateTool)
    assert tool._allowed_targets == ["specialist"]
    assert tool._max_iterations_per_sub == 7 and tool._timeout_seconds == 30
    cast(MagicMock, b.run_agent).set_background_queue.assert_called_once_with(
        harness.background_queue
    )


def test_allow_list_filters_sub_agents_and_empty_allows_all() -> None:
    subs = [agent_cfg("b"), agent_cfg("c")]
    filtered = draft(agent_cfg("p", delegation_enabled=True, allowed_targets=["b"]))
    open_one = draft(agent_cfg("q", delegation_enabled=True))
    registry: Any = FakeRegistry([filtered.cfg, open_one.cfg], subs)

    _wire_delegation(filtered, global_cfg(), registry, {}, _harness())
    _wire_delegation(open_one, global_cfg(), registry, {}, _harness())

    assert cast(DelegateTool, filtered.tools._tools["delegate"])._allowed_targets == ["b"]
    assert cast(DelegateTool, open_one.tools._tools["delegate"])._allowed_targets == ["b", "c"]


def test_without_eligible_sub_agents_no_delegate() -> None:
    b = draft(agent_cfg("p", delegation_enabled=True, allowed_targets=["ghost"]))
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("b")])

    _wire_delegation(b, global_cfg(), registry, {}, _harness())

    assert "delegate" not in b.tools._tools


def test_build_child_resolves_against_caller_and_unknown_gives_none() -> None:
    b = draft(agent_cfg("late-a", delegation_enabled=True))
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("late-b")])

    _wire_delegation(b, global_cfg(), registry, {}, _harness())

    tool = cast(DelegateTool, b.tools._tools["delegate"])
    child = tool._build_child("late-b")
    assert isinstance(child, RunAgentOneShotUseCase)
    assert child._llm is b.llm, "el hijo efímero hereda el LLM del caller"
    assert child._tools is b.tools
    assert tool._build_child("ghost") is None


def test_section_discovery_exits_delta_raw_registry() -> None:
    b = draft(agent_cfg("parent", delegation_enabled=True))
    raw = {
        "id": "deep_research",
        "name": "Deep Research Agent",
        "description": "Autonomous sub-agent\nfor in-depth research.",
        "tools": {"allowed": ["web_search", "write_file"]},
    }
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("deep_research")], raw={"deep_research": raw})

    _wire_delegation(b, global_cfg(), registry, {}, _harness())

    section = _section(b)
    assert section is not None
    assert "Deep Research Agent" in section
    assert "Autonomous sub-agent for in-depth research." in section
    assert "web_search, write_file (subset of this agent's toolkit)" in section


def test_without_delta_raw_section_falls_back_agent_built_and_skips_unknown() -> None:
    b = draft(agent_cfg("parent", delegation_enabled=True))
    target = draft(
        agent_cfg("agent-b").model_copy(update={"description": "Specialist B."}),
        tools=("web_search", "fetch_url"),
    )
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("agent-b"), agent_cfg("ghost")], raw={})

    _wire_delegation(b, global_cfg(), registry, {"agent-b": target}, _harness())

    section = _section(b)
    assert section is not None
    assert "agent-b" in section and "Specialist B." in section
    assert "web_search" in section and "fetch_url" in section
    assert "ghost" not in section


def test_all_targets_unknown_does_not_leave_section() -> None:
    b = draft(agent_cfg("parent", delegation_enabled=True))
    registry: Any = FakeRegistry([b.cfg], [agent_cfg("ghost")], raw={})

    _wire_delegation(b, global_cfg(), registry, {}, _harness())

    assert "delegate" in b.tools._tools
    assert _section(b) is None


# --- scheduler y contexto del turno ------------------------------------------


def test_wire_scheduler_registers_tool_with_config_agent() -> None:
    b = draft(agent_cfg("my-agent"))
    harness = _harness()
    cfg = global_cfg()
    cfg.user.timezone = "Europe/Madrid"

    _wire_scheduler(b, cfg, harness)

    tool = cast(SchedulerTool, b.tools._tools["scheduler"])
    assert isinstance(tool, SchedulerTool)
    assert tool._agent_id == "my-agent" and tool._user_timezone == "Europe/Madrid"
    assert tool._uc is harness.scheduler.use_case and tool._runner is harness.scheduler.service
    assert b.scheduler == (harness.scheduler, "Europe/Madrid")


def test_tool_scheduler_reads_context_turn_in_progress() -> None:
    b = draft(agent_cfg("a"))
    _wire_scheduler(b, global_cfg(), _harness())
    read = cast(SchedulerTool, b.tools._tools["scheduler"])._get_channel_context

    assert read() is None
    ctx = ChannelContext(channel_type="telegram", user_id="42")
    token = set_current_channel_context(ctx)
    try:
        assert read() is ctx
    finally:
        reset_current_channel_context(token)
    assert read() is None


async def test_two_turns_concurrent_see_each_one_its_context() -> None:
    """Regresión de la race con cross-user leak: el contexto es un ContextVar por task."""
    seen: dict[str, ChannelContext | None] = {}

    async def turn(user_id: str) -> None:
        token = set_current_channel_context(
            ChannelContext(channel_type="telegram", user_id=user_id)
        )
        try:
            await asyncio.sleep(0)
            seen[user_id] = turn_context.get_channel_context()
        finally:
            reset_current_channel_context(token)

    await asyncio.gather(turn("1"), turn("2"))

    assert seen["1"] is not None and seen["1"].user_id == "1"
    assert seen["2"] is not None and seen["2"].user_id == "2"


# --- telegram ----------------------------------------------------------------


def test_without_token_no_outbound_nor_telegram_tools() -> None:
    b = draft(agent_cfg("a"))

    _wire_telegram_tools(b, global_cfg(), _harness(), _Registries())

    assert b.outbounds.list_channels() == []
    assert not any(n.startswith(("send_to_telegram", "download_from")) for n in b.tools._tools)


def test_with_token_has_outbound_and_three_tools_resolve_bot_late() -> None:
    b = draft(agent_cfg("a", channels={"telegram": {"enabled": True, "token": "T"}}))
    registries = _Registries()

    _wire_telegram_tools(b, global_cfg(), _harness(telegram_file_repo=MagicMock()), registries)

    assert b.outbounds.list_channels() == ["telegram"]
    assert {"send_to_telegram", "send_telegram_message", "download_from_telegram"} <= set(
        b.tools._tools
    )
    assert b.telegram_file_downloader is not None
    bot = MagicMock()
    registries.bots["a"] = bot
    assert cast(TelegramFileDownloader, b.telegram_file_downloader)._get_telegram_bot() is bot


# --- send_file ------------------------------------------------------------------


def _outbound(name: str) -> MagicMock:
    adapter = MagicMock()
    adapter.channel_name = name
    adapter.capabilities.return_value = set(OutboundKind)
    adapter.send = AsyncMock()
    return adapter


def test_send_file_not_registered_without_gateway_nor_telegram_outbound() -> None:
    b = draft(agent_cfg("a"))

    _wire_send_file(b, global_cfg())

    assert "send_file" not in b.tools._tools


def test_send_file_registered_for_gateway_agent() -> None:
    b = draft(agent_cfg("a"))
    b.outbounds.register(_outbound("gateway"))

    _wire_send_file(b, global_cfg())

    assert "send_file" in b.tools._tools


def test_send_file_registered_for_telegram_agent_keeping_send_to_telegram() -> None:
    b = draft(agent_cfg("a", channels={"telegram": {"enabled": True, "token": "T"}}))
    _wire_telegram_tools(b, global_cfg(), _harness(telegram_file_repo=MagicMock()), _Registries())

    _wire_send_file(b, global_cfg())

    assert {"send_file", "send_to_telegram"} <= set(b.tools._tools)


async def test_send_file_gateway_cap_comes_from_the_listener_config(tmp_path: Path) -> None:
    b = draft(agent_cfg("a"))
    b.workspace = tmp_path
    gateway = _outbound("gateway")
    b.outbounds.register(gateway)
    cfg = global_cfg()
    cfg.listeners["gateway"] = GatewayListenerConfig(max_agent_file_mb=1)
    _wire_send_file(b, cfg)
    (tmp_path / "big.bin").write_bytes(b"x" * (1024 * 1024 + 1))
    ctx = ChannelContext(channel_type="gateway", user_id="marta", chat_id="s1", reply_to="marta/s1")

    token = set_current_channel_context(ctx)
    try:
        result = await b.tools._tools["send_file"].execute(content_type="file", filename="big.bin")
    finally:
        reset_current_channel_context(token)

    assert result.success is False
    assert "1 MB" in (result.error or "")
    gateway.send.assert_not_awaited()


@pytest.mark.parametrize("tool_name", ["send_file", "send_artifact"])
async def test_file_tools_read_the_turn_scope_of_a_turn_without_sender(
    tmp_path: Path, tool_name: str
) -> None:
    """The wired tools fall back to the turn's conversation (a scheduled ``agent_send``)."""
    b = draft(agent_cfg("a"))
    b.workspace = tmp_path
    gateway = _outbound("gateway")
    b.outbounds.register(gateway)
    _wire_send_file(b, global_cfg())
    (tmp_path / "informe.pdf").write_bytes(b"%PDF")
    (tmp_path / "artifacts" / "page").mkdir(parents=True)
    (tmp_path / "artifacts" / "page" / "index.html").write_text("<h1>x</h1>")
    args = (
        {"content_type": "file", "filename": "informe.pdf"}
        if tool_name == "send_file"
        else {"path": "artifacts/page"}
    )

    token = set_current_turn_scope(TurnScope("gateway", "s1"))
    try:
        result = await b.tools._tools[tool_name].execute(**args)
    finally:
        reset_current_turn_scope(token)

    assert result.success is True, result.error
    assert gateway.send.await_args.kwargs["chat_id"] == "s1"


async def test_send_file_default_gateway_cap_is_150_mb(tmp_path: Path) -> None:
    b = draft(agent_cfg("a"))
    b.workspace = tmp_path
    b.outbounds.register(_outbound("gateway"))
    _wire_send_file(b, global_cfg())

    tool = cast(SendFileTool, b.tools._tools["send_file"])

    assert tool._max_bytes_by_channel == {"gateway": 150 * 1024 * 1024}


def test_send_artifact_registered_with_send_file() -> None:
    b = draft(agent_cfg("a"))
    b.outbounds.register(_outbound("gateway"))

    _wire_send_file(b, global_cfg())

    assert {"send_file", "send_artifact"} <= set(b.tools._tools)


def test_send_artifact_not_registered_without_gateway_nor_telegram_outbound() -> None:
    b = draft(agent_cfg("a"))

    _wire_send_file(b, global_cfg())

    assert "send_artifact" not in b.tools._tools


async def test_send_artifact_gateway_cap_comes_from_the_listener_config(tmp_path: Path) -> None:
    b = draft(agent_cfg("a"))
    b.workspace = tmp_path
    gateway = _outbound("gateway")
    b.outbounds.register(gateway)
    cfg = global_cfg()
    cfg.listeners["gateway"] = GatewayListenerConfig(max_agent_file_mb=1)
    _wire_send_file(b, cfg)
    folder = tmp_path / "artifacts" / "big"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("x")
    (folder / "data.bin").write_bytes(os.urandom(1024 * 1024 + 1))
    ctx = ChannelContext(channel_type="gateway", user_id="marta", chat_id="s1", reply_to="marta/s1")

    token = set_current_channel_context(ctx)
    try:
        result = await b.tools._tools["send_artifact"].execute(path="artifacts/big")
    finally:
        reset_current_channel_context(token)

    assert result.success is False
    assert "1 MB" in (result.error or "")
    gateway.send.assert_not_awaited()


# --- get_identidad: scope de la tool memory (judgment-day PR1, W2) ------------


def _identity_with(ctx: ChannelContext | None, scope: TurnScope | None) -> IdentityScope | None:
    token_ctx = set_current_channel_context(ctx)
    token_scope = set_current_turn_scope(scope)
    try:
        return turn_context.get_identity()
    finally:
        reset_current_turn_scope(token_scope)
        reset_current_channel_context(token_ctx)


def test_get_identity_with_identity_turn_returns() -> None:
    ctx = ChannelContext(channel_type="telegram", user_id="7", chat_id="42")
    identity = IdentityScope("user", "alberto")

    assert _identity_with(ctx, TurnScope("telegram", "42", identity)) == identity


def test_get_identity_without_identity_and_with_ctx_is_conversation_ctx() -> None:
    ctx = ChannelContext(channel_type="telegram", user_id="7", chat_id="42")

    assert _identity_with(ctx, TurnScope("telegram", "42")) == IdentityScope("telegram", "42")


def test_get_identity_without_identity_nor_ctx_is_global() -> None:
    """Scheduler / ``[bg-N]`` sin identidad: ``None`` = recuerdo global (como antes)."""
    assert _identity_with(None, TurnScope("", "")) is None
    assert _identity_with(None, TurnScope("telegram", "42")) is None
