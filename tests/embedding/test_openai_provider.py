"""``OpenAIEmbeddingProvider``: tope de entrada, red de seguridad ante 400 y errores legibles.

Caso real (bg-1001): un texto de 60.388 chars llegó sin tocar a ``text-embedding-3-small``
(máx. 8192 tokens) y OpenAI contestó 400. El error logueado no incluía el cuerpo de la
respuesta, así que la causa no se podía diagnosticar desde el log.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
import respx

from inaki.embedding.base import ResolvedEmbeddingConfig
from inaki.embedding.openai import MAX_INPUT_CHARS, OpenAIEmbeddingProvider
from inaki.shared.errors import EmbeddingError

ENDPOINT = "https://api.openai.com/v1/embeddings"
_VEC = [0.5] * 384
_OK = {"data": [{"embedding": _VEC}]}
_API_KEY = "sk-secreta-que-no-debe-aparecer"


def _provider() -> OpenAIEmbeddingProvider:
    return OpenAIEmbeddingProvider(
        ResolvedEmbeddingConfig(
            provider="openai",
            model_dirname="models/x",
            model="text-embedding-3-small",
            dimension=384,
            cache_filename="cache.db",
            api_key=_API_KEY,
        )
    )


def _context_error(code: str | None = "context_length_exceeded") -> httpx.Response:
    return httpx.Response(
        400,
        json={
            "error": {
                "message": (
                    "This model's maximum context length is 8192 tokens, however you "
                    "requested 15000 tokens. Please reduce your prompt."
                ),
                "type": "invalid_request_error",
                "param": None,
                "code": code,
            }
        },
    )


def _sent(route: respx.Route, index: int) -> str:
    return json.loads(route.calls[index].request.content)["input"]


@respx.mock
async def test_short_text_travels_intact() -> None:
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_OK))

    vec = await _provider().embed_query("hola mundo")

    assert vec == _VEC
    assert _sent(route, 0) == "hola mundo"


@respx.mock
async def test_huge_text_is_trimmed_keeping_head(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="inaki.embedding.openai")
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_OK))
    text = "CABEZA" + "x" * 60_000 + "COLA"

    await _provider().embed_query(text)

    sent = _sent(route, 0)
    assert len(sent) == MAX_INPUT_CHARS
    assert sent.startswith("CABEZA")
    assert "COLA" not in sent
    assert route.call_count == 1


@respx.mock
async def test_query_trim_is_debug(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="inaki.embedding.openai")
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_OK))

    await _provider().embed_query("x" * (MAX_INPUT_CHARS + 10))

    trims = [r for r in caplog.records if "recort" in r.getMessage().lower()]
    assert trims and all(r.levelno == logging.DEBUG for r in trims)


@respx.mock
async def test_passage_trim_is_warning_with_lengths(caplog) -> None:
    """Un passage se indexa: recortarlo pierde contenido guardado → WARNING."""
    caplog.set_level(logging.DEBUG, logger="inaki.embedding.openai")
    respx.post(ENDPOINT).mock(return_value=httpx.Response(200, json=_OK))
    long_text = MAX_INPUT_CHARS + 1234

    await _provider().embed_passage("x" * long_text)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(long_text) in warnings[0].getMessage()
    assert str(MAX_INPUT_CHARS) in warnings[0].getMessage()


@respx.mock
async def test_400_context_retries_with_half() -> None:
    route = respx.post(ENDPOINT).mock(side_effect=[_context_error(), httpx.Response(200, json=_OK)])
    text = "y" * 20_000

    vec = await _provider().embed_query(text)

    assert vec == _VEC
    assert route.call_count == 2
    assert len(_sent(route, 1)) == 10_000


@respx.mock
async def test_400_context_detected_by_message_without_code() -> None:
    """Defensivo: si OpenAI no manda ``code``, el mensaje alcanza."""
    route = respx.post(ENDPOINT).mock(
        side_effect=[_context_error(code=None), httpx.Response(200, json=_OK)]
    )

    await _provider().embed_query("y" * 100)

    assert route.call_count == 2


@respx.mock
async def test_400_context_retries_at_most_twice() -> None:
    route = respx.post(ENDPOINT).mock(return_value=_context_error())

    with pytest.raises(EmbeddingError):
        await _provider().embed_query("y" * 20_000)

    assert route.call_count == 3  # original + 2 recortes a la mitad
    assert [len(_sent(route, i)) for i in range(3)] == [20_000, 10_000, 5_000]


@respx.mock
async def test_other_400_fails_immediately_with_body_in_message() -> None:
    body = {"error": {"message": "Invalid value for 'dimensions'", "code": "bad_dims"}}
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(400, json=body))

    with pytest.raises(EmbeddingError) as info:
        await _provider().embed_query("hola")

    assert route.call_count == 1
    message = str(info.value)
    assert "400" in message
    assert "Invalid value for 'dimensions'" in message


@respx.mock
async def test_error_body_is_truncated_and_without_credentials() -> None:
    respx.post(ENDPOINT).mock(return_value=httpx.Response(401, text="Z" * 5000))

    with pytest.raises(EmbeddingError) as info:
        await _provider().embed_query("hola")

    message = str(info.value)
    assert "Z" * 300 in message
    assert "Z" * 1000 not in message
    assert _API_KEY not in message
    assert "Bearer" not in message


@respx.mock
async def test_429_keeps_retrying_as_before(monkeypatch) -> None:
    async def without_wait(_seg: float) -> None:
        return None

    monkeypatch.setattr("inaki.embedding.openai.asyncio.sleep", without_wait)
    route = respx.post(ENDPOINT).mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json=_OK)]
    )

    assert await _provider().embed_query("hola") == _VEC
    assert route.call_count == 2
