"""El composition root inyecta el ``IIdentityGate`` a cada bot por ``TelegramBotPorts``."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from inaki.channels.telegram.wiring import build_telegram_bot_ports


def _source() -> SimpleNamespace:
    registry = MagicMock()
    registry.list_channels.return_value = []
    return SimpleNamespace(
        run_agent=MagicMock(),
        history=MagicMock(),
        scope_registry=MagicMock(),
        consolidate_memory=None,
        reconcile_memory=None,
        schedule_task=None,
        manual_task_runner=None,
        process_photo=None,
        transcribe_audio=None,
        telegram_file_repo=None,
        telegram_file_downloader=None,
        channel_outbound_registry=registry,
        tools=MagicMock(),
    )


def test_bot_receives_gate(fake_identity_gate) -> None:
    ports = build_telegram_bot_ports(_source(), fake_identity_gate)

    assert ports.identity_gate is fake_identity_gate
