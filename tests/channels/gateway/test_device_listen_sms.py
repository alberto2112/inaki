"""``listen_sms``: qué viaja al teléfono y que es solo del dueño (la suscripción vive en el teléfono)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.device_tools import ListenSmsTool, SendSmsTool
from inaki.channels.gateway.devices import TIMEOUTS_SECONDS, DeviceHub, DeviceResponse
from tests.channels.gateway.test_devices import (
    DEV,
    FakeCentral,
    Phone,
    _grant,
    _hub,
    _scope_of,
)


def _tool(central: Any) -> ListenSmsTool:
    return ListenSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"), agent=DEV)


@pytest.mark.parametrize(
    ("sent", "travels"),
    [
        (
            {"action": "start", "number": " +34600 ", "purpose": "cena"},
            {"action": "start", "number": "+34600", "purpose": "cena"},
        ),
        (
            {
                "action": "start",
                "number": "600",
                "purpose": "cena",
                "context": "el viernes",
                "hours": 48,
            },
            {
                "action": "start",
                "number": "600",
                "purpose": "cena",
                "context": "el viernes",
                "hours": 48,
            },
        ),
        (
            {"action": "stop", "number": "600", "purpose": "x"},
            {"action": "stop", "number": "600"},
        ),
        ({"action": "list", "number": "600"}, {"action": "list"}),
    ],
)
async def test_what_travels_to_the_phone(sent: dict[str, Any], travels: dict[str, Any]) -> None:
    central = FakeCentral(DeviceResponse(True, {"listening": True}))

    result = await _tool(central).execute(**sent)

    assert result.success
    assert json.loads(result.output) == {"listening": True}
    assert central.calls == [("marta", "listen_sms", travels)]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"action": "pause"},
        {"action": "start", "purpose": "cena"},
        {"action": "start", "number": "600"},
        {"action": "stop"},
        {"action": "list", "owner": "Pedro"},
    ],
)
async def test_invalid_args_do_not_reach_the_phone(args: dict[str, Any]) -> None:
    central = FakeCentral(DeviceResponse(True, {}))

    result = await _tool(central).execute(**args)

    assert (result.error, result.retryable) == ("invalid_args", False)
    assert central.calls == []


def test_it_has_no_owner_and_waits_for_the_confirmation() -> None:
    schema = _tool(None).parameters_schema

    assert "owner" not in schema["properties"]
    assert schema["required"] == ["action"]
    assert (schema["properties"]["hours"]["minimum"], schema["properties"]["hours"]["maximum"]) == (
        1,
        504,
    )
    assert TIMEOUTS_SECONDS["listen_sms"] == 120.0


@pytest.mark.parametrize(
    "error", ["already_listening", "session_failed", "not_in_contacts", "device_timeout"]
)
async def test_its_errors_are_explained_and_not_retried(error: str) -> None:
    result = await _tool(FakeCentral(DeviceResponse.failure(error, "x"))).execute(action="list")

    assert (result.error, result.retryable) == (error, False)
    assert error in ListenSmsTool.description


async def test_the_model_sees_it_only_with_a_phone_of_the_user(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    Phone(hub, "pedro", "p")
    _grant(central, "p", ["listen_sms", "send_sms"], shared=True)
    sms = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"), agent=DEV)

    assert sms.available()
    assert not _tool(central).available()

    Phone(hub, "marta", "m")
    _grant(central, "m", ["listen_sms"])
    assert _tool(central).available()


async def test_a_text_over_three_sms_reaches_the_model_with_what_fits() -> None:
    central = FakeCentral(DeviceResponse.failure("text_too_long", "4 SMS, max 3"))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"), agent=DEV)  # type: ignore[arg-type,return-value]

    result = await tool.execute(to=["600"], text="x" * 500)

    assert (result.error, result.retryable) == ("text_too_long", False)
    assert json.loads(result.output)["detalle"] == "4 SMS, max 3"
    assert "text_too_long" in SendSmsTool.description
