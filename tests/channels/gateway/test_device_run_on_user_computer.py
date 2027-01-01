"""``run_on_user_computer``: un comando en el ordenador del usuario. Qué viaja, cuánto se espera,
que es solo del dueño y que cortar la llamada avisa al dispositivo para que mate el comando."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.device_tools import RunOnUserComputerTool
from inaki.channels.gateway.devices import DeviceHub, DeviceResponse
from tests.channels.gateway.test_devices import DEV, FakeCentral, Phone, _grant, _hub, _scope_of

NAME = "run_on_user_computer"


def _tool(central: Any) -> RunOnUserComputerTool:
    return RunOnUserComputerTool(
        get_central=lambda: central, get_turn_scope=_scope_of("marta"), agent=DEV
    )


async def _next(device: Phone) -> tuple[str, dict[str, Any]]:
    """El próximo evento del flujo, del tipo que sea."""
    chunk = await asyncio.wait_for(device.stream.__anext__(), 1)
    lines = dict(line.split(": ", 1) for line in chunk.strip().split("\n"))
    assert "id" not in lines
    return lines["event"], json.loads(lines["data"])


@pytest.mark.parametrize(
    ("sent", "travels"),
    [
        ({"command": "ls"}, {"command": "ls", "timeout": 120}),
        (
            {"command": " ls\n", "working_dir": "~/x", "timeout": 900},
            {"command": " ls\n", "working_dir": "~/x", "timeout": 900},
        ),
    ],
)
async def test_what_travels_to_the_computer(sent: dict[str, Any], travels: dict[str, Any]) -> None:
    answer = {"exit_code": 3, "output": "no", "computer": "Mac", "os": "macOS"}
    central = FakeCentral(DeviceResponse(True, answer))

    result = await _tool(central).execute(**sent)

    # Un comando que falla es un resultado: el código va en la respuesta.
    assert result.success
    assert json.loads(result.output) == answer
    assert central.calls == [("marta", NAME, travels)]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"command": "  "},
        {"command": ["ls"]},
        {"command": "ls", "timeout": 0},
        {"command": "ls", "timeout": 901},
        {"command": "ls", "timeout": True},
        {"command": "ls", "timeout": "10"},
        {"command": "ls", "working_dir": 3},
        {"command": "ls", "cwd": "/"},
        {"command": "ls", "owner": "Pedro"},
    ],
)
async def test_invalid_args_run_nothing(args: dict[str, Any]) -> None:
    central = FakeCentral(DeviceResponse(True, {}))

    result = await _tool(central).execute(**args)

    assert (result.error, result.retryable) == ("invalid_args", False)
    assert central.calls == []


def test_it_has_no_owner_and_a_stop_may_cut_it() -> None:
    tool = _tool(None)

    assert set(tool.parameters_schema["properties"]) == {"command", "working_dir", "timeout"}
    assert tool.parameters_schema["required"] == ["command"]
    assert tool.interruptible
    assert not tool.aliases
    assert "shell_exec" in tool.description


@pytest.mark.parametrize(
    "error",
    [
        "device_timeout",
        "rejected_by_user",
        "confirmation_timeout",
        "invalid_working_dir",
        "start_failed",
        "tool_disabled",
    ],
)
async def test_its_errors_are_explained_and_never_retried(error: str) -> None:
    result = await _tool(FakeCentral(DeviceResponse.failure(error, "x"))).execute(command="ls")

    assert (result.success, result.error, result.retryable) == (False, error, False)
    assert error in RunOnUserComputerTool.description


async def test_the_wait_leaves_time_to_confirm_and_to_run(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    hub = _hub(tmp_path)
    central = DeviceHub(hub, clock=lambda: now)
    _grant(central, "mac", [NAME])
    mac = Phone(hub, "marta", "mac")

    running = asyncio.create_task(_tool(central).execute(command="ls", timeout=300))
    call = await mac.next_call()
    central.resolver("mac", call["call_id"], DeviceResponse(True, {"exit_code": 0}))

    assert (await running).success
    expires = datetime.fromisoformat(call["expires_at"])
    assert expires - now == timedelta(seconds=120 + 300 + 10)
    # Contestada: no hay nada que cortar.
    assert await mac.nothing()


async def test_a_stop_tells_the_computer_to_end_the_command(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "mac", [NAME])
    mac, other = Phone(hub, "marta", "mac"), Phone(hub, "marta", "otro")

    running = asyncio.create_task(_tool(central).execute(command="sleep 300"))
    call = await mac.next_call()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert await _next(mac) == ("device.tool_cancel", {"call_id": call["call_id"]})
    assert await other.nothing()
    assert central.in_flight() == 0


async def test_a_call_that_expires_is_ended_too(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "mac", [NAME])
    mac = Phone(hub, "marta", "mac")

    response = await central.call_device("marta", DEV, NAME, {"command": "ls"}, wait=0.05)

    assert response.error == "device_timeout"
    call = await mac.next_call()
    assert await _next(mac) == ("device.tool_cancel", {"call_id": call["call_id"]})


async def test_the_other_tools_send_no_cancel(tmp_path: Path) -> None:
    """Cortar un ``send_sms`` a medias no es lo que nadie pidió."""
    hub = _hub(tmp_path)
    central = DeviceHub(hub, timeouts={"send_sms": 0.05})
    _grant(central, "movil", ["send_sms"])
    phone = Phone(hub, "marta", "movil")

    await central.call_device("marta", DEV, "send_sms", {})

    await phone.next_call()
    assert await phone.nothing()


async def test_the_model_sees_it_only_if_a_computer_of_the_user_granted_it(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    tool = _tool(central)
    _grant(central, "de-luis", [NAME], shared=True)
    Phone(hub, "luis", "de-luis")
    Phone(hub, "marta", "movil")

    assert not tool.available()
    result = await tool.execute(command="ls")
    assert result.error == "not_granted"
    assert "phone" not in result.output
    assert "computer" in result.output

    _grant(central, "mac", [NAME])
    Phone(hub, "marta", "mac")
    assert tool.available()


async def test_without_a_device_it_speaks_of_the_computer(tmp_path: Path) -> None:
    result = await _tool(DeviceHub(_hub(tmp_path))).execute(command="ls")

    assert result.error == "device_unavailable"
    assert "phone" not in result.output
    assert "owner" not in result.output


async def test_the_log_never_carries_the_command(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "mac", [NAME])
    Phone(hub, "marta", "mac")

    with caplog.at_level("DEBUG"):
        await central.call_device("marta", DEV, NAME, {"command": "echo secreto123"}, wait=0.05)

    assert caplog.records
    assert "secreto123" not in caplog.text
