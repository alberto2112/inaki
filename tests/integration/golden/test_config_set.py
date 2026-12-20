"""Camino dorado 4: ``config`` con ``operation: set`` de punta a punta, con las piezas REALES.

Un turno de operador le pide al agente cambiar su modelo; el cambio se valida con el
loader y las factories reales, queda en el store EN MEMORIA, pide un reload que lo
APLICA, y el re-bootstrap (el mismo camino que ``bootstrap_fn``) levanta un runtime
que corre con el valor nuevo y lo reporta con el origen ``runtime``. Un ``/reload``
manual lo devuelve al disco y avisa qué descartó.

Solo se falsean los bordes externos (LLM, embedder, API de Telegram). El LLM falso
sigue un guion: pide la tool y después contesta con texto.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.kernel.domain.llm_response import LLMResponse
from inaki.shared.channel_context import ChannelContext

from .conftest import AGENT_ID, USER_ID, FakeLLM


class ScriptedLLM(FakeLLM):
    """Responde con las respuestas del guion en orden; agotado, texto plano."""

    def __init__(self, script: list[LLMResponse] | None = None) -> None:
        super().__init__("(fin del guion)")
        self.script = list(script or [])

    async def complete(self, messages, system_prompt, tools=None):
        response = await super().complete(messages, system_prompt, tools)
        return self.script.pop(0) if self.script else response


def request_config_set(path: str, value: object) -> LLMResponse:
    return LLMResponse(
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "config",
                    "arguments": json.dumps({"operation": "set", "path": path, "value": value}),
                },
            }
        ]
    )


@pytest.fixture
def fake_llm() -> ScriptedLLM:
    return ScriptedLLM()


@pytest.fixture
def store():
    from inaki.config.runtime_overrides import RuntimeOverrides

    return RuntimeOverrides()


def _assemble(config_files, store):
    from inaki.app.assembly import assemble
    from inaki.config import AgentRegistry, ensure_user_config, load_global_config

    config_dir, agents_dir = config_files
    ensure_user_config(config_dir, agents_dir)
    global_config, global_raw = load_global_config(config_dir)
    registry = AgentRegistry(agents_dir, global_raw)
    return assemble(global_config, registry, config_dir=config_dir, overrides=store)


@pytest.fixture
def harness(config_files, external_edges, store):
    """El composition root REAL con el store del proceso, como ``run_daemon_mode``."""
    return _assemble(config_files, store)


def _rebootstrap(config_files, store):
    """Lo que hace ``bootstrap_fn`` tras un reload: bootstrap con el store + ensamblar."""
    from inaki.app.assembly import assemble
    from inaki.app.bootstrap import bootstrap

    config_dir, agents_dir = config_files
    global_config, registry = bootstrap(config_dir, agents_dir, overrides=store)
    return assemble(global_config, registry, config_dir=config_dir, overrides=store)


def _private_update(text: str) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = int(USER_ID)
    update.effective_chat.id = int(USER_ID)
    update.effective_chat.type = "private"
    update.message.chat.id = int(USER_ID)
    update.message.chat.type = "private"
    update.message.text = text
    update.message.location = None
    update.message.from_user.id = int(USER_ID)
    update.message.from_user.username = "alberto"
    update.message.from_user.first_name = "Alberto"
    update.message.from_user.last_name = None
    update.message.reply_text = AsyncMock(return_value=None)
    update.message.set_reaction = AsyncMock(return_value=None)
    return update


@pytest.fixture
def bot(harness):
    from inaki.channels.telegram.bot import TelegramBot
    from inaki.channels.telegram.wiring import build_telegram_bot_ports, build_telegram_bot_settings
    from tests.channels.telegram.conftest import OpenGate

    agent = harness.get_agent(AGENT_ID)
    with patch("inaki.channels.telegram.bot.Application"):
        return TelegramBot(
            build_telegram_bot_settings(agent.agent_config),
            build_telegram_bot_ports(agent, OpenGate(operators=(USER_ID,))),
        )


async def _config_get(runtime, path: str) -> str:
    result = await runtime.get_agent(AGENT_ID).tools.execute(
        "config", {"operation": "get", "path": path}, operator=False
    )
    return result.output


async def test_operator_private_accepts_requests_reload_and_restart_applies_it(
    config_files, harness, store, bot, fake_llm: ScriptedLLM
) -> None:
    fake_llm.script = [
        request_config_set("llm.model", "modelo-nuevo"),
        LLMResponse.of_text("Listo, me reinicio con modelo-nuevo."),
    ]
    update = _private_update("cambiá tu modelo a modelo-nuevo")

    await bot._handle_message(update, context=None)

    # La respuesta del turno SE ENTREGÓ, y el reload ya estaba pedido en modo "aplicar".
    assert "me reinicio con modelo-nuevo" in update.message.reply_text.await_args.args[0]
    assert harness.reloader.was_triggered()
    assert harness.reloader.mode == "aplicar"
    assert store.paths_runtime(AGENT_ID) == {"llm.model"}

    # El re-bootstrap (mismo camino que `bootstrap_fn`) corre con el valor nuevo.
    new_value = _rebootstrap(config_files, store)
    assert new_value.get_agent(AGENT_ID).agent_config.llm.model == "modelo-nuevo"
    read_mark = await _config_get(new_value, "llm.model")
    assert "'modelo-nuevo'" in read_mark and "[runtime]" in read_mark

    # Con los canales arriba, el hook de arranque avisa al chat que lo pidió (una vez).
    from inaki.app.bootstrap import post_startup_warnings
    from inaki.kernel.domain.outbound_kind import OutboundKind

    telegram = MagicMock()
    telegram.channel_name = "telegram"
    telegram.capabilities.return_value = {OutboundKind.TEXT}
    telegram.send = AsyncMock()
    new_value.get_agent(AGENT_ID).channel_outbound_registry.register(telegram)

    await post_startup_warnings(store)(new_value)
    await post_startup_warnings(store)(new_value)

    telegram.send.assert_awaited_once()
    assert telegram.send.await_args is not None
    sent = telegram.send.await_args.kwargs
    assert (sent["chat_id"], sent["kind"]) == (USER_ID, OutboundKind.TEXT)
    assert "llm.model = 'modelo-nuevo'" in sent["text"]


async def test_manual_reload_returns_to_disk_and_warns_what_it_discarded(
    config_files, harness, store, bot, fake_llm: ScriptedLLM
) -> None:
    fake_llm.script = [request_config_set("llm.model", "modelo-nuevo"), LLMResponse.of_text("ok")]
    await bot._handle_message(_private_update("cambiá tu modelo"), context=None)
    new_value = _rebootstrap(config_files, store)
    assert new_value.get_agent(AGENT_ID).agent_config.llm.model == "modelo-nuevo"

    discarded = new_value.reloader.request_reload()

    assert discarded == [f"{AGENT_ID}: llm.model = 'modelo-nuevo'"]
    assert store.take_warnings() == []  # el aviso de éxito tampoco corresponde: no se aplicó
    assert new_value.reloader.mode == "descartar"
    returned = _rebootstrap(config_files, store)
    assert returned.get_agent(AGENT_ID).agent_config.llm.model == "modelo-falso"
    assert "[runtime]" not in await _config_get(returned, "llm.model")


async def test_in_a_group_is_rejected_without_touching_store_or_requesting_reload(
    harness, store, fake_llm: ScriptedLLM
) -> None:
    fake_llm.script = [
        request_config_set("llm.model", "modelo-nuevo"),
        LLMResponse.of_text("no puedo"),
    ]
    group = ChannelContext(channel_type="telegram", user_id=AGENT_ID, chat_id="-1001")

    response = await harness.get_agent(AGENT_ID).run_agent.execute(
        "cambiá tu modelo", ctx=group, is_operator=False
    )

    assert response == "no puedo"
    assert store.paths_runtime(AGENT_ID) == frozenset()
    assert not harness.reloader.was_triggered()
    seen_by_llm = " ".join(str(m.content) for m in fake_llm.calls[1]["messages"])
    assert "Accepted" not in seen_by_llm


async def test_missing_provider_is_rejected_by_adapter_verification(
    harness, store, fake_llm: ScriptedLLM
) -> None:
    fake_llm.script = [
        request_config_set("llm.provider", "inexistente"),
        LLMResponse.of_text("no se pudo"),
    ]
    operator = ChannelContext(channel_type="telegram", user_id=USER_ID, chat_id=USER_ID)

    await harness.get_agent(AGENT_ID).run_agent.execute(
        "usá otro proveedor", ctx=operator, is_operator=True
    )

    seen_by_llm = " ".join(str(m.content) for m in fake_llm.calls[1]["messages"])
    assert "Rejected, nothing was changed" in seen_by_llm
    assert "inexistente" in seen_by_llm
    assert store.paths_runtime(AGENT_ID) == frozenset()
    assert not harness.reloader.was_triggered()


async def test_secret_is_not_changed_even_in_an_operator_turn(
    harness, store, fake_llm: ScriptedLLM
) -> None:
    fake_llm.script = [
        request_config_set("providers.openrouter.api_key", "sk-robada"),
        LLMResponse.of_text("no"),
    ]
    operator = ChannelContext(channel_type="telegram", user_id=USER_ID, chat_id=USER_ID)

    await harness.get_agent(AGENT_ID).run_agent.execute(
        "cambiá tu api key", ctx=operator, is_operator=True
    )

    seen_by_llm = " ".join(str(m.content) for m in fake_llm.calls[1]["messages"])
    assert "cannot be changed at runtime" in seen_by_llm
    assert store.paths_runtime(AGENT_ID) == frozenset()
    assert not harness.reloader.was_triggered()


async def test_in_a_group_config_read_runs_and_set_does_not(
    harness, store, fake_llm: ScriptedLLM
) -> None:
    """Privilegio por operación con las piezas reales: la MISMA tool, dos veredictos."""
    reading = LLMResponse(
        tool_calls=[
            {
                "id": "call_get",
                "type": "function",
                "function": {
                    "name": "config",
                    "arguments": json.dumps({"operation": "get", "path": "llm.model"}),
                },
            }
        ]
    )
    fake_llm.script = [
        reading,
        request_config_set("llm.model", "modelo-nuevo"),
        LLMResponse.of_text("fin"),
    ]
    group = ChannelContext(channel_type="telegram", user_id=AGENT_ID, chat_id="-1001")

    await harness.get_agent(AGENT_ID).run_agent.execute(
        "qué modelo usás y cambialo", ctx=group, is_operator=False
    )

    after_get = " ".join(str(m.content) for m in fake_llm.calls[1]["messages"])
    assert "llm.model = 'modelo-falso'" in after_get
    after_set = " ".join(str(m.content) for m in fake_llm.calls[2]["messages"])
    assert "la operación 'set' de la tool 'config'" in after_set
    assert store.paths_runtime(AGENT_ID) == frozenset()
    assert not harness.reloader.was_triggered()
