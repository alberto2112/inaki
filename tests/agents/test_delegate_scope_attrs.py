"""``delegate`` lee el scope por atributos, no desempaquetando la tupla."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import IdentityScope
from tests.agents.test_delegate_tool import _make_async_tool


async def test_no_desempaqueta_tupla() -> None:
    caller_container = MagicMock()
    caller_container.get_turn_scope = MagicMock(
        return_value=TurnScope("telegram", "42", IdentityScope("user", "ana"))
    )
    tool, queue, _ = _make_async_tool(caller_container=caller_container)

    await tool.execute(agent_id="researcher", task="x")

    kwargs = queue.enqueue.await_args.kwargs
    assert kwargs["channel"] == "telegram"
    assert kwargs["chat_id"] == "42"
