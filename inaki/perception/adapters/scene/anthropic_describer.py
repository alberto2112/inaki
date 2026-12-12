"""Adaptador de descripción de escena via Anthropic Messages API.

Implementa ``ISceneDescriberPort`` usando el endpoint multimodal de Anthropic.
Se auto-descubre via ``PROVIDER_NAME`` (mismo patrón que los LLM providers).

Endpoint: POST https://api.anthropic.com/v1/messages
Headers requeridos: x-api-key, anthropic-version, content-type.
Payload: mensaje de usuario con bloque imagen (base64) + bloque texto (prompt).
Response: content[0].text
"""

from __future__ import annotations

import base64
import logging

import httpx

from inaki.perception.adapters.scene._media_type import detect_media_type
from inaki.perception.ports.scene import ISceneDescriberPort
from inaki.shared.errors import SceneDescriptionError

PROVIDER_NAME = "anthropic"

logger = logging.getLogger(__name__)

_PROMPT_DEFAULT = (
    "Describe the scene in this image."
    "Include the setting, the people present, relevant objects, and visible activities."
    "Be precise and objective."
)

_ANTHROPIC_VERSION = "2023-06-01"
_ENDPOINT = "https://api.anthropic.com/v1/messages"
_MAX_TOKENS = 1024


class AnthropicSceneDescriberAdapter(ISceneDescriberPort):
    """Describe imágenes usando Anthropic Claude con visión multimodal."""

    def __init__(
        self,
        api_key: str,
        model: str,
        prompt_template: str | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._prompt_template = prompt_template
        self._headers = {
            "x-api-key": api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    def _resolver_prompt(self, prompt: str | None) -> str:
        if prompt is not None:
            return prompt
        if self._prompt_template is not None:
            return self._prompt_template
        return _PROMPT_DEFAULT

    async def describe_image(
        self,
        image_bytes: bytes,
        prompt: str | None = None,
    ) -> str:
        """Describe the scene of an image using Claude multimodal.

        Args:
            image_bytes: Bytes de la imagen (JPEG, PNG, GIF o WebP).
            prompt: Prompt personalizado. Si es None, usa prompt_template o el default.

        Returns:
            Description of the scene.

        Raises:
            SceneDescriptionError: Si el formato no es soportado, o si Anthropic
                falla, timeout o error HTTP.
        """
        prompt_text = self._resolver_prompt(prompt)
        media_type = detect_media_type(image_bytes)
        b64_data = base64.b64encode(image_bytes).decode()

        payload = {
            "model": self._model,
            "max_tokens": _MAX_TOKENS,
            "system": prompt_text,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": b64_data,
                            },
                        },
                    ],
                }
            ],
        }

        try:
            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.post(
                    _ENDPOINT,
                    headers=self._headers,
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            body = exc.response.text[:500]
            raise SceneDescriptionError(
                f"Anthropic HTTP {exc.response.status_code}: {body}"
            ) from exc
        except httpx.HTTPError as exc:
            raise SceneDescriptionError(f"Error de conexión con Anthropic: {exc}") from exc

        try:
            text = data["content"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise SceneDescriptionError(f"Respuesta de Anthropic inesperada: {data}") from exc

        logger.info("Anthropic escena descrita: %d chars", len(text))
        return text
