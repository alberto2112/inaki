"""``take_photo`` y ``take_screenshot``: la imagen sube como respuesta a la llamada, se guarda en
el workspace del agente y el modelo recibe la ruta y, si hay describer, la descripción."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from inaki.channels.gateway.device_routes import MAX_CAPTURE_BYTES
from inaki.channels.gateway.device_tools import TakePhotoTool, TakeScreenshotTool
from inaki.channels.gateway.devices import TIMEOUTS_SECONDS, DeviceHub, DeviceResponse
from tests.channels.gateway.test_devices import (
    DEV,
    FakeCentral,
    Phone,
    _grant,
    _scope_of,
    http,  # noqa: F401 — fixture
)

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 32
Http = tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]]
Describe = Callable[[bytes, str | None], Awaitable[str | None]]


def _tool(
    cls: type[TakePhotoTool] | type[TakeScreenshotTool],
    central: FakeCentral,
    workspace: Path,
    describe: Describe | None = None,
) -> Any:
    return cls(
        get_central=lambda: central,  # type: ignore[arg-type,return-value]
        get_turn_scope=_scope_of("marta"),
        agent=DEV,
        workspace=str(workspace),
        describe=describe,
    )


async def _pending(app: Any, tool: str = "take_photo") -> tuple[asyncio.Task[DeviceResponse], str]:
    central: DeviceHub = app.state.devices
    _grant(central, "a", [tool])
    phone = Phone(app.state.hub, "marta", "a")
    task = asyncio.create_task(central.call_device("marta", DEV, tool, {}))
    return task, (await phone.next_call())["call_id"]


@pytest.mark.parametrize("tool", ["take_photo", "take_screenshot"])
def test_captures_wait_for_human_confirmation(tool: str) -> None:
    assert TIMEOUTS_SECONDS[tool] == 120.0


async def test_image_answers_the_call_once_and_only_from_its_device(http: Http) -> None:  # noqa: F811
    client, app, h = http
    task, call_id = await _pending(app)
    url = f"/v1/device/tool-calls/{call_id}/image"

    other = await client.post(url, content=JPEG, headers=h["b"])
    ok = await client.post(url, content=JPEG, headers=h["a"])
    dup = await client.post(url, content=JPEG, headers=h["a"])

    assert (other.status_code, other.json()["error"]) == (404, "llamada_desconocida")
    assert ok.status_code == 204
    assert (dup.status_code, dup.json()["error"]) == (409, "llamada_resuelta")
    assert await task == DeviceResponse(ok=True, result={}, image=JPEG)


async def test_invalid_or_too_large_image_leaves_the_call_open(http: Http) -> None:  # noqa: F811
    client, app, h = http
    task, call_id = await _pending(app)
    url = f"/v1/device/tool-calls/{call_id}/image"

    not_image = await client.post(url, content=b"<svg/>", headers=h["a"])
    large = await client.post(url, content=JPEG + b"x" * MAX_CAPTURE_BYTES, headers=h["a"])

    assert (not_image.status_code, not_image.json()["error"]) == (422, "imagen_invalida")
    assert (large.status_code, large.json()["error"]) == (413, "imagen_demasiado_grande")
    assert not task.done()
    assert (await client.post(url, content=JPEG, headers=h["a"])).status_code == 204
    await task


async def test_image_is_refused_for_a_tool_that_is_not_a_capture(http: Http) -> None:  # noqa: F811
    client, app, h = http
    task, call_id = await _pending(app, "notify")

    r = await client.post(f"/v1/device/tool-calls/{call_id}/image", content=JPEG, headers=h["a"])

    assert (r.status_code, r.json()["error"]) == (422, "llamada_sin_imagen")
    task.cancel()


async def test_photo_is_saved_and_described_with_the_question(tmp_path: Path) -> None:
    asked: list[tuple[bytes, str | None]] = []

    async def describe(image: bytes, question: str | None) -> str | None:
        asked.append((image, question))
        return "Una mesa."

    central = FakeCentral(DeviceResponse(True, {}, image=JPEG))
    result = await _tool(TakePhotoTool, central, tmp_path, describe).execute(question="¿Qué hay?")

    body = json.loads(result.output)
    assert result.success
    assert body["description"] == "Una mesa."
    path = Path(body["path"])
    assert path.is_relative_to(tmp_path) and path.suffix == ".jpg"
    assert path.read_bytes() == JPEG
    assert asked == [(JPEG, "¿Qué hay?")]
    # La pregunta se queda en el servidor; la cámara por defecto es la trasera.
    assert central.calls == [("marta", "take_photo", {"camera": "back"})]


async def test_photo_with_front_camera_and_with_an_unknown_one(tmp_path: Path) -> None:
    central = FakeCentral(DeviceResponse(True, {}, image=JPEG))
    tool = _tool(TakePhotoTool, central, tmp_path)

    assert (await tool.execute(camera="front")).success
    bad = await tool.execute(camera="lateral")

    assert (bad.success, bad.error) == (False, "invalid_args")
    assert central.calls == [("marta", "take_photo", {"camera": "front"})]


@pytest.mark.parametrize("fails", [False, True])
async def test_screenshot_without_description_says_so(tmp_path: Path, fails: bool) -> None:
    async def broken(image: bytes, question: str | None) -> str | None:
        raise RuntimeError("proveedor caído")

    central = FakeCentral(DeviceResponse(True, {}, image=JPEG))
    tool = _tool(TakeScreenshotTool, central, tmp_path, broken if fails else None)
    result = await tool.execute()

    body = json.loads(result.output)
    assert result.success and Path(body["path"]).is_file()
    assert "description" not in body and body["note"]
    assert central.calls == [("marta", "take_screenshot", {})]


async def test_ok_without_image_is_an_error(tmp_path: Path) -> None:
    central = FakeCentral(DeviceResponse(True, {}))
    result = await _tool(TakePhotoTool, central, tmp_path).execute()

    assert (result.success, result.error) == (False, "missing_image")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        ("device_timeout", True),
        ("rejected_by_user", False),
        ("camera_unavailable", False),
        ("secure_window", False),
        ("accessibility_disabled", False),
        ("not_supported", False),
    ],
)
async def test_capture_only_retries_timeout(tmp_path: Path, error: str, retryable: bool) -> None:
    central = FakeCentral(DeviceResponse.failure(error))
    result = await _tool(TakeScreenshotTool, central, tmp_path).execute()

    assert (result.error, result.retryable) == (error, retryable)


@pytest.mark.parametrize("camera", ["", 0, False])
async def test_a_falsy_camera_is_invalid(tmp_path: Path, camera: object) -> None:
    central = FakeCentral(DeviceResponse(True, {}, image=JPEG))
    result = await _tool(TakePhotoTool, central, tmp_path).execute(camera=camera)
    assert (result.success, result.error) == (False, "invalid_args")
    assert central.calls == []
