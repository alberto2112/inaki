"""``tool_ok``: la app sabe si una tool falló al releer la conversación (``resultado-de-tools``)."""

from __future__ import annotations

import pytest

from inaki.channels.gateway.ephemerals import validate_history
from inaki.channels.gateway.messages import message_json
from inaki.shared.message import Message, Role


@pytest.mark.parametrize("ok", [True, False])
def test_tool_message_says_how_it_ended_and_survives_the_ephemeral_round_trip(ok: bool):
    sent = message_json(1, Message(role=Role.TOOL, content="x", tool_call_id="c", tool_ok=ok))

    assert sent["tool_ok"] is ok
    assert validate_history([sent], 10)[0].tool_ok is ok


def test_unknown_outcome_is_left_out():
    assert "tool_ok" not in message_json(1, Message(role=Role.TOOL, content="x", tool_call_id="c"))
