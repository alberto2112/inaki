"""``inaki.agents.wiring``: el hijo efímero y la sección de descubrimiento, puros."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from inaki.agents.wiring import build_discovery_section, build_ephemeral_child
from inaki.kernel.ports.turn_tracer_port import NullTurnTracer
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from tests.app.conftest import agent_cfg


def _sub(**overrides: object) -> dict:
    raw: dict = {"id": "researcher", "name": "Researcher", "description": "Investiga."}
    raw.update(overrides)
    return raw


def _child(raw: dict, *, llm: AsyncMock | None = None, tools: object | None = None):
    return build_ephemeral_child(
        raw,
        caller_cfg=agent_cfg("coordinator"),
        caller_llm=llm or AsyncMock(),
        tools=tools or MagicMock(),  # type: ignore[arg-type]
        tracer=NullTurnTracer(),
    )


def test_inherits_caller_llm_instance_without_override() -> None:
    llm = AsyncMock()
    child = _child(_sub(), llm=llm)
    assert isinstance(child, RunAgentOneShotUseCase)
    assert child._llm is llm


def test_with_llm_override_builds_new_instance_with_caller_providers() -> None:
    sentinel = AsyncMock()
    with patch("inaki.agents.wiring.LLMProviderFactory.create", return_value=sentinel) as create:
        child = _child(_sub(llm={"model": "child-model"}))
    assert child._llm is sentinel
    llm_cfg, providers = create.call_args[0]
    assert llm_cfg.model == "child-model" and llm_cfg.provider == "openrouter"
    assert "openrouter" in providers, "el hijo hereda el registry providers del caller"


def test_reuses_caller_tools_and_uses_sub_prompt() -> None:
    tools = MagicMock()
    child = _child(_sub(system_prompt="Sos un investigador."), tools=tools)
    assert child._tools is tools
    assert child._cfg.system_prompt == "Sos un investigador."


def test_sub_allow_list_travels_as_frozenset_and_absent_is_none() -> None:
    with_ = _child(_sub(tools={"allowed": ["read_file", "web_search"]}))
    without = _child(_sub())
    assert with_._cfg.allowed_tools == frozenset({"read_file", "web_search"})
    assert without._cfg.allowed_tools is None


def test_each_call_builds_a_different_instance() -> None:
    assert _child(_sub()) is not _child(_sub())


# --- descubrimiento ----------------------------------------------------------


def test_raw_delta_takes_precedence_over_built_agent() -> None:
    target = MagicMock(name="B", description="Container-side.", tool_names=["container_tool"])
    target.name = "B"
    raw = {"id": "b", "name": "Agent B", "description": "Raw-side description."}

    section = build_discovery_section(
        "parent", ["b"], get_sub_agent_raw=lambda _: raw, describe_agent=lambda _: target
    )

    assert "Raw-side description." in section
    assert "container_tool" not in section
    assert "inherits this agent's full toolkit" in section


def test_without_targets_or_all_unknown_there_is_no_section() -> None:
    assert (
        build_discovery_section("p", [], get_sub_agent_raw=None, describe_agent=lambda _: None)
        == ""
    )
    assert (
        build_discovery_section(
            "p", ["ghost"], get_sub_agent_raw=lambda _: None, describe_agent=lambda _: None
        )
        == ""
    )


# --- prompt de descubrimiento: la pausa needs_input (REQ-BGD-13) -------------


def _section_with_one_target() -> str:
    raw = {"id": "b", "name": "Agent B", "description": "Hace cosas."}
    return build_discovery_section(
        "parent", ["b"], get_sub_agent_raw=lambda _: raw, describe_agent=lambda _: None
    )


def test_prompt_explains_pause_and_resume_without_saying_stateless() -> None:
    section = _section_with_one_target()

    assert "stateless" not in section
    assert "needs_input" in section
    assert 'delegate(resume="bg-N", task=' in section


def test_prompt_keeps_not_using_child_for_chat() -> None:
    section = _section_with_one_target()

    assert "not a chat partner" in section
    assert "tight back-and-forth" in section


def test_prompt_says_to_ask_user_unless_answer_is_known() -> None:
    section = _section_with_one_target()

    assert "ask the user" in section
    assert "unless you already know the answer" in section
    assert "never start a new delegation for a paused task" in section.lower()


def test_prompt_says_the_result_arrives_later_and_how_to_chain_steps() -> None:
    section = _section_with_one_target()

    assert "always runs in background" in section
    assert "end your turn" in section
    assert "[bg-N]" in section
    assert "give the whole chain to one agent" in section
