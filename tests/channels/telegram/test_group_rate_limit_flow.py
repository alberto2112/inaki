"""El rate limit de grupos visto desde ``GroupFlow``: quién gasta presupuesto y quién lo re-arma.

Cierra la pinza de ``test_rate_limit.py`` (la política aislada) con el flujo que
la usa: el presupuesto se gasta al EMITIR (``flush_buffer``), no al recibir, y el
gate del cooldown corta el flush ANTES de programarlo.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from inaki.channels.telegram.group_flow import GroupFlow
from inaki.channels.telegram.rate_limit import GroupRateLimit
from inaki.channels.telegram.reactions import Reactions


class _TurnsFake:
    """``TurnRunner`` de mentira: devuelve si el turno emitió o no."""

    def __init__(self, replied: bool) -> None:
        self._replied = replied
        self.calls = 0

    async def run_group(
        self, chat_id: str, chat_type: str, last_sender: dict, *, query: str | None = None
    ) -> bool:
        self.calls += 1
        return self._replied


def _flow(rate_limit: GroupRateLimit, *, replied: bool = True) -> tuple[GroupFlow, _TurnsFake]:
    turns = _TurnsFake(replied)
    flow = GroupFlow(
        history=MagicMock(record_user_message=AsyncMock()),
        agent_id="inaki",
        behavior="autonomous",
        bot_username=None,
        min_delay=0.0,
        max_delay=0.0,
        reactions=Reactions(private=False, groups=False),
        rate_limit=rate_limit,
        turns=turns,  # type: ignore[arg-type]
    )
    return flow, turns


def _policy(max_count: int = 2) -> GroupRateLimit:
    return GroupRateLimit(enabled=True, agent_id="inaki", max_count=max_count, window_seconds=300)


def _human_update(chat_id: int = -100123, *, is_bot: bool = False) -> MagicMock:
    update = MagicMock()
    update.effective_chat.id = chat_id
    update.effective_chat.type = "supergroup"
    msg = update.message
    msg.text = "hola grupo"
    msg.chat.id = chat_id
    msg.from_user.is_bot = is_bot
    msg.reply_to_message = None
    msg.entities = []
    msg.set_reaction = AsyncMock()
    return update


async def test_emitted_reply_spends_one_intervention() -> None:
    """N mensajes coalescidos en un flush = UNA intervención."""
    policy = _policy(max_count=2)
    flow, turns = _flow(policy)

    await flow.flush_buffer("-100123", "supergroup")
    assert policy.cooldown("-100123") is None
    await flow.flush_buffer("-100123", "supergroup")

    assert turns.calls == 2
    cooling_down = policy.cooldown("-100123")
    assert cooling_down is not None and cooling_down.consecutive == 2


async def test_skipping_turn_does_not_spend_budget() -> None:
    """``__SKIP__`` es silencio: el freno sano del modo autónomo no se cobra."""
    policy = _policy(max_count=1)
    flow, _ = _flow(policy, replied=False)

    for _ in range(5):
        await flow.flush_buffer("-100123", "supergroup")

    assert policy.cooldown("-100123") is None


async def test_in_cooldown_flush_is_not_scheduled() -> None:
    policy = _policy(max_count=1)
    policy.record_response("-100123")
    history = MagicMock(record_user_message=AsyncMock())
    flow, _ = _flow(policy)
    flow._history = history

    update = _human_update(is_bot=True)  # otro bot: no re-arma
    with patch(
        "inaki.channels.telegram.group_flow.format_group_message", return_value="x said: hola"
    ):
        await flow.handle_message(update, "hola", "supergroup")

    assert flow.pending_tasks == {}, "enfriando: el mensaje se persiste pero no se responde"
    history.record_user_message.assert_awaited_once()


async def test_human_lifts_cooldown_in_same_message() -> None:
    """El re-armado va ANTES del gate: el mensaje que lo levanta ya se contesta."""
    policy = _policy(max_count=1)
    policy.record_response("-100123")
    flow, _ = _flow(policy)
    flow.schedule_flush = MagicMock()  # type: ignore[method-assign]

    with patch(
        "inaki.channels.telegram.group_flow.format_group_message", return_value="juan said: hola"
    ):
        await flow.handle_message(_human_update(), "hola", "supergroup")

    flow.schedule_flush.assert_called_once_with("-100123", "supergroup")
    assert policy.cooldown("-100123") is None
