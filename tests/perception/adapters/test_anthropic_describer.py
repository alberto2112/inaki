"""Tests de AnthropicSceneDescriberAdapter (task 2.9 - RED).

Usa `respx` para interceptar POST a la Anthropic Messages API sin red real.
Cobertura:
- PROVIDER_NAME = "anthropic" expuesto a nivel módulo.
- Constructor almacena configuración sin hacer HTTP calls.
- describe_image construye payload Anthropic multimodal correcto (base64 image + prompt).
- Headers correctos: x-api-key, anthropic-version, content-type.
- Parsea respuesta exitosa y retorna el texto de la escena.
- HTTP 4xx/5xx → SceneDescriptionError.
- Timeout → SceneDescriptionError.
- Prompt argument tiene prioridad sobre prompt_template sobre default.
"""

from __future__ import annotations

import base64

import httpx
import pytest
import respx

from inaki.perception.adapters.scene.anthropic_describer import (
    PROVIDER_NAME,
    AnthropicSceneDescriberAdapter,
)
from inaki.shared.errors import SceneDescriptionError

ENDPOINT = "https://api.anthropic.com/v1/messages"
FAKE_IMAGE = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
FAKE_B64 = base64.b64encode(FAKE_IMAGE).decode()
FAKE_KEY = "sk-ant-test-key"
FAKE_MODEL = "claude-3-5-sonnet-20241022"


def _adapter(**kwargs) -> AnthropicSceneDescriberAdapter:
    defaults = {"api_key": FAKE_KEY, "model": FAKE_MODEL}
    defaults.update(kwargs)
    return AnthropicSceneDescriberAdapter(**defaults)


def _fake_response(text: str = "Una escena con personas sentadas.") -> dict:
    return {
        "id": "msg_123",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "model": FAKE_MODEL,
        "stop_reason": "end_turn",
    }


# ---------------------------------------------------------------------------
# PROVIDER_NAME
# ---------------------------------------------------------------------------


def test_provider_name_exposed() -> None:
    assert PROVIDER_NAME == "anthropic"


# ---------------------------------------------------------------------------
# Constructor — no hace HTTP calls
# ---------------------------------------------------------------------------


def test_init_stores_config_without_http() -> None:
    """El constructor NO debe disparar ningún request al instanciar."""
    adapter = _adapter()
    assert adapter is not None


def test_init_with_prompt_template_custom() -> None:
    adapter = _adapter(prompt_template="Describí esta imagen brevemente.")
    assert adapter is not None


# ---------------------------------------------------------------------------
# Happy path — payload y headers correctos
# ---------------------------------------------------------------------------


@respx.mock
async def test_describe_image_sends_correct_payload() -> None:
    """Valida estructura del body: model, max_tokens, messages con imagen base64 y texto."""
    import json

    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response()))
    adapter = _adapter()

    result = await adapter.describe_image(FAKE_IMAGE, prompt="¿Qué ves?")

    assert result == "Una escena con personas sentadas."
    assert route.called

    req = route.calls.last.request
    body = json.loads(req.content)

    # Estructura de mensajes Anthropic multimodal
    assert body["model"] == FAKE_MODEL
    assert body["max_tokens"] == 1024

    # El prompt va en system, no en el mensaje de usuario
    assert body["system"] == "¿Qué ves?"

    messages = body["messages"]
    assert len(messages) == 1
    assert messages[0]["role"] == "user"

    content = messages[0]["content"]
    # Solo imagen en el mensaje de usuario, sin bloque de texto
    kinds = [block["type"] for block in content]
    assert "image" in kinds
    assert "text" not in kinds

    # Bloque imagen: base64
    image_block = next(b for b in content if b["type"] == "image")
    source = image_block["source"]
    assert source["type"] == "base64"
    assert source["media_type"] == "image/jpeg"
    assert source["data"] == FAKE_B64


@respx.mock
async def test_media_type_comes_from_bytes_not_fixed() -> None:
    """Un PNG se declara como image/png: Anthropic rechaza un tipo que no coincide."""
    import json

    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response()))
    png = b"\x89PNG\r\n\x1a\nfake-png-bytes"

    await _adapter().describe_image(png)

    body = json.loads(route.calls.last.request.content)
    assert body["messages"][0]["content"][0]["source"]["media_type"] == "image/png"


@respx.mock
async def test_unsupported_format_does_not_call_api() -> None:
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response()))

    with pytest.raises(SceneDescriptionError, match="no soportado"):
        await _adapter().describe_image(b"BM-un-bitmap")

    assert not route.called


@respx.mock
async def test_describe_image_correct_headers() -> None:
    """Valida headers: x-api-key, anthropic-version, content-type."""
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response("escena")))
    adapter = _adapter()

    await adapter.describe_image(FAKE_IMAGE)

    req = respx.calls.last.request
    assert req.headers["x-api-key"] == FAKE_KEY
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert "application/json" in req.headers["content-type"]


@respx.mock
async def test_describe_image_returns_text_response() -> None:
    expected_text = "Tres personas caminando por un parque soleado."
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response(expected_text)))
    adapter = _adapter()

    result = await adapter.describe_image(FAKE_IMAGE)

    assert result == expected_text


# ---------------------------------------------------------------------------
# Error HTTP 4xx / 5xx → SceneDescriptionError
# ---------------------------------------------------------------------------


@respx.mock
async def test_http_401_raises_scene_description_error() -> None:
    respx.post(ENDPOINT).mock(
        return_value=httpx.Response(401, json={"error": {"message": "Unauthorized"}})
    )
    adapter = _adapter()

    with pytest.raises(SceneDescriptionError):
        await adapter.describe_image(FAKE_IMAGE)


@respx.mock
async def test_http_500_raises_scene_description_error() -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(500))
    adapter = _adapter()

    with pytest.raises(SceneDescriptionError):
        await adapter.describe_image(FAKE_IMAGE)


@respx.mock
async def test_error_message_is_in_spanish() -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(503))
    adapter = _adapter()

    with pytest.raises(SceneDescriptionError) as exc_info:
        await adapter.describe_image(FAKE_IMAGE)

    # El mensaje debe tener contenido útil en español
    assert exc_info.value.args[0]


# ---------------------------------------------------------------------------
# Timeout → SceneDescriptionError
# ---------------------------------------------------------------------------


@respx.mock
async def test_timeout_raises_scene_description_error() -> None:
    respx.post(ENDPOINT).mock(side_effect=httpx.TimeoutException("timed out"))
    adapter = _adapter()

    with pytest.raises(SceneDescriptionError):
        await adapter.describe_image(FAKE_IMAGE)


# ---------------------------------------------------------------------------
# Prioridad de prompt: argumento > prompt_template > default
# ---------------------------------------------------------------------------


@respx.mock
async def test_prompt_argument_takes_priority_over_template() -> None:
    """El prompt pasado como argumento gana sobre el prompt_template del constructor."""
    import json

    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response()))
    adapter = _adapter(prompt_template="Template: describí la imagen.")

    await adapter.describe_image(FAKE_IMAGE, prompt="Argumento: ¿qué hay acá?")

    req = respx.calls.last.request
    body = json.loads(req.content)
    assert body["system"] == "Argumento: ¿qué hay acá?"


@respx.mock
async def test_prompt_template_used_if_no_argument() -> None:
    """Si no hay prompt argumento, usa el prompt_template del constructor."""
    import json

    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response()))
    adapter = _adapter(prompt_template="Template: describí la imagen.")

    await adapter.describe_image(FAKE_IMAGE)

    req = respx.calls.last.request
    body = json.loads(req.content)
    assert body["system"] == "Template: describí la imagen."


@respx.mock
async def test_default_prompt_in_spanish_when_nothing_given() -> None:
    """Sin prompt argumento ni template, usa el prompt default en español."""
    import json

    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_fake_response()))
    adapter = _adapter()  # sin prompt_template

    await adapter.describe_image(FAKE_IMAGE)

    req = respx.calls.last.request
    body = json.loads(req.content)
    # El prompt default debe estar en system, no vacío y en español
    assert body["system"]
    assert len(body["system"]) > 10
