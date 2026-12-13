"""``RunAgentUseCase.execute(identidad=)``: guardar/leer la identidad y digest/hot por identidad.

Cubre 1.4.1 (resolver y guardar la identidad del turno) y 1.4.2 (digest y memoria
caliente según la identidad, dentro de la carpeta del agente: ``people/<slug>/`` para
el canal reservado ``user``, ``groups/<canal>/<chat>/`` para el resto).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.channel_context import ChannelContext, TurnScope, current_turn_scope
from inaki.shared.identity import IdentityScope


@pytest.fixture
def root(tmp_path):
    """Carpeta del agente en un tmp (``agents/main/test``)."""
    path = tmp_path / "agents" / "main" / "test"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def uc(
    root, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    settings = build_run_agent_settings(agent_config, agent_dir=str(root))
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=settings,
    )


async def _run(uc: RunAgentUseCase, **kwargs) -> tuple[TurnScope | None, dict]:
    """Ejecuta un turno y devuelve el scope visto por el tool loop y sus kwargs."""
    seen: list[tuple[TurnScope | None, dict]] = []

    async def spy_loop(*_args, **kw) -> str:
        seen.append((current_turn_scope(), kw))
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=spy_loop):
        await uc.execute("hola", **kwargs)
    assert len(seen) == 1
    return seen[0]


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


async def _turn_prompt(uc: RunAgentUseCase, **kwargs) -> str:
    _, kw = await _run(uc, **kwargs)
    return kw["system_prompt"]


# --- 1.4.1 -----------------------------------------------------------------


async def test_execute_with_identity_saves_it(uc, mock_history):
    identity = IdentityScope("user", "alberto")

    scope, _ = await _run(uc, channel="telegram", chat_id="42", identity=identity)

    mock_history.save_identity.assert_awaited_once_with(
        uc._settings.agent_id, IdentityScope("telegram", "42"), identity
    )
    mock_history.load_identity.assert_not_awaited()
    assert scope == TurnScope("telegram", "42", identity)


async def test_execute_without_identity_reads_saved_one(uc, mock_history):
    """Scheduler / ``[bg-N]``: sin identidad explícita, la conversación ya tiene una."""
    saved_item = IdentityScope("user", "alberto")
    mock_history.load_identity.return_value = saved_item

    scope, _ = await _run(uc, channel="telegram", chat_id="42")

    mock_history.load_identity.assert_awaited_once_with(uc._settings.agent_id, "telegram", "42")
    mock_history.save_identity.assert_not_awaited()
    assert scope is not None and scope.identity == saved_item


async def test_execute_without_anything_uses_conversation(uc, mock_history):
    scope, _ = await _run(uc, channel="telegram", chat_id="42")

    mock_history.save_identity.assert_not_awaited()
    assert scope == TurnScope("telegram", "42")
    assert scope.identity is None
    assert scope.identity_key == IdentityScope("telegram", "42")


# --- 1.4.2 -----------------------------------------------------------------


async def test_digest_uses_identity(uc, root):
    _write(root / "people" / "alberto" / "digest.md", "DIGEST-DEL-USUARIO")
    _write(root / "groups" / "telegram" / "42" / "digest.md", "DIGEST-DE-LA-CONVERSACION")

    prompt = await _turn_prompt(
        uc, channel="telegram", chat_id="42", identity=IdentityScope("user", "alberto")
    )

    assert "DIGEST-DEL-USUARIO" in prompt
    assert "DIGEST-DE-LA-CONVERSACION" not in prompt


async def test_digest_without_identity_is_the_conversation_one(uc, root):
    _write(root / "groups" / "telegram" / "42" / "digest.md", "DIGEST-DE-LA-CONVERSACION")

    prompt = await _turn_prompt(uc, channel="telegram", chat_id="42")

    assert "DIGEST-DE-LA-CONVERSACION" in prompt


async def test_hot_memory_follows_the_user_identity_not_the_conversation(uc, root):
    _write(root / "people" / "alberto" / "hot.md", "CTX-USUARIO")
    _write(root / "groups" / "telegram" / "42" / "hot.md", "CTX-CHAT")
    ctx = ChannelContext(channel_type="telegram", user_id="9", chat_id="42")

    prompt = await _turn_prompt(
        uc, channel="telegram", chat_id="42", ctx=ctx, identity=IdentityScope("user", "alberto")
    )

    assert "CTX-USUARIO" in prompt
    assert "CTX-CHAT" not in prompt


async def test_context_id_is_slug_with_user_channel(uc, root):
    uc._settings = uc._settings.model_copy(update={"system_prompt": "ctx={{CHANNEL.CONTEXTID}}"})
    ctx = ChannelContext(channel_type="telegram", user_id="9", chat_id="42")

    prompt = await _turn_prompt(uc, ctx=ctx, identity=IdentityScope("user", "alberto"))

    assert "ctx=alberto" in prompt


async def test_cli_without_identity_context_id_is_user_id_and_has_no_hot_memory(uc, root):
    """Sin identidad el CLI no tiene carpeta de entidad: ``{{CHANNEL.CONTEXTID}}`` sigue
    siendo el ``user_id`` pero no se inyecta memoria caliente."""
    _write(root / "groups" / "cli" / "local" / "hot.md", "CTX-CLI")
    uc._settings = uc._settings.model_copy(update={"system_prompt": "ctx={{CHANNEL.CONTEXTID}}"})
    ctx = ChannelContext(channel_type="cli", user_id="local")

    prompt = await _turn_prompt(uc, ctx=ctx)

    assert "ctx=local" in prompt
    assert "CTX-CLI" not in prompt


async def test_cli_with_user_identity_shares_hot_memory_with_other_channels(uc, root):
    """S5: el CLI pasa ``("user", slug)`` y lee el mismo ``people/<slug>/hot.md``."""
    _write(root / "people" / "alberto" / "hot.md", "CTX-COMPARTIDO")
    ctx = ChannelContext(channel_type="cli", user_id="local")

    prompt = await _turn_prompt(uc, ctx=ctx, identity=IdentityScope("user", "alberto"))

    assert "CTX-COMPARTIDO" in prompt


async def test_channel_instructions_of_conversation_channel(uc, root):
    _write(root / "channels" / "telegram.md", "COMUN-TELEGRAM")
    _write(root / "channels" / "user.md", "NO-ES-UN-CANAL")
    _write(root / "people" / "alberto" / "hot.md", "CTX-USUARIO")
    ctx = ChannelContext(channel_type="telegram", user_id="9", chat_id="42")

    prompt = await _turn_prompt(
        uc, channel="telegram", chat_id="42", ctx=ctx, identity=IdentityScope("user", "alberto")
    )

    assert "COMUN-TELEGRAM\n\nCTX-USUARIO" in prompt
    assert "NO-ES-UN-CANAL" not in prompt


async def test_inspect_reads_digest_of_saved_identity(uc, root, mock_history):
    """``inspect`` muestra lo que vería el turno: digest por la identidad guardada."""
    mock_history.load_identity.return_value = IdentityScope("user", "alberto")
    _write(root / "people" / "alberto" / "digest.md", "DIGEST-DEL-USUARIO")
    _write(root / "groups" / "telegram" / "42" / "digest.md", "DIGEST-DE-LA-CONVERSACION")

    result = await uc.inspect("hola", channel="telegram", chat_id="42")

    assert result.memory_digest == "DIGEST-DEL-USUARIO"
    mock_history.save_identity.assert_not_awaited()


async def test_identity_resolution_failure_does_not_leak_context(uc, mock_history):
    """Si ``history.db`` falla al resolver la identidad, el ContextVar del canal se
    restaura igual (judgment-day PR1, W1)."""
    from inaki.shared.channel_context import current_channel_context

    mock_history.load_identity.side_effect = RuntimeError("database is locked")
    ctx = ChannelContext(channel_type="telegram", user_id="7", chat_id="42")

    with pytest.raises(RuntimeError):
        await uc.execute("hola", ctx=ctx)

    assert current_channel_context() is None
    assert current_turn_scope() is None
