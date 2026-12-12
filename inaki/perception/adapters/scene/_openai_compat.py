"""Lógica compartida para adaptadores compatibles con OpenAI Chat Completions.

OpenAI, Groq y DeepSeek usan el mismo formato de payload (OpenAI-compatible).
Esta función privada evita duplicación entre los adaptadores.
NO exportar: es un detalle de implementación del paquete scene.
"""

from __future__ import annotations

import base64
import logging

import httpx

from inaki.perception.adapters.scene._media_type import detect_media_type
from inaki.shared.errors import SceneDescriptionError

logger = logging.getLogger(__name__)

_PROMPT_DEFAULT = (
    "Describe the scene in this image."
    "Include the setting, the people present, relevant objects, and visible activities."
    "Be precise and objective."
)

MAX_TOKENS = 1024


def resolver_prompt(
    prompt: str | None,
    prompt_template: str | None,
) -> str:
    """Resuelve el prompt con prioridad: argumento > template > default."""
    if prompt is not None:
        return prompt
    if prompt_template is not None:
        return prompt_template
    return _PROMPT_DEFAULT


async def describe_image_openai_compat(
    image_bytes: bytes,
    prompt: str,
    model: str,
    base_url: str,
    headers: dict[str, str],
    provider_name: str,
    output_params: dict | None = None,
) -> str:
    """Llama a un endpoint compatible con OpenAI Chat Completions (visión multimodal).

    Args:
        image_bytes: Bytes de la imagen (JPEG, PNG, GIF o WebP).
        prompt: Texto del prompt (ya resuelto por el adaptador).
        modelo: Nombre del modelo a usar.
        base_url: URL del endpoint (chat/completions).
        headers: Headers HTTP ya construidos por el adaptador.
        nombre_proveedor: Nombre del proveedor para mensajes de error.
        parametros_salida: Parámetros de generación propios del vendor (la clave del
            tope de tokens, ``thinking``…). None = ``max_completion_tokens`` de OpenAI.

    Returns:
        Texto de descripción de la escena.

    Raises:
        SceneDescriptionError: Si el formato no es soportado o el proveedor falla.
    """
    media_type = detect_media_type(image_bytes)
    b64_data = base64.b64encode(image_bytes).decode()

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": prompt,
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{media_type};base64,{b64_data}",
                        },
                    },
                ],
            },
        ],
        **(output_params or {"max_completion_tokens": MAX_TOKENS}),
    }

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                base_url,
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:500]
        raise SceneDescriptionError(
            f"{provider_name} HTTP {exc.response.status_code}: {body}"
        ) from exc
    except httpx.HTTPError as exc:
        raise SceneDescriptionError(f"Error de conexión con {provider_name}: {exc}") from exc

    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise SceneDescriptionError(f"Respuesta de {provider_name} inesperada: {data}") from exc

    logger.info("%s escena descrita: %d chars", provider_name, len(text))
    return text
