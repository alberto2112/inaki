from __future__ import annotations

from typing import Protocol

from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.shared.message import MessageOrigin


class ILLMDispatcher(Protocol):
    async def dispatch(
        self,
        agent_id: str,
        prompt: str | None = None,
        tools_override: list[dict] | None = None,
        intermediate_sink: IIntermediateSink | None = None,
        channel: str = "",
        chat_id: str = "",
        ephemeral: bool = False,
        skip_marker: str | None = None,
        skip_routing: bool = False,
        origin: MessageOrigin | None = None,
        discard_input_on_failure: bool = False,
    ) -> str: ...
