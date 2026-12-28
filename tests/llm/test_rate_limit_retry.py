"""Reintento ante saturación del proveedor (429/503/529), común a todos los providers.

Incidente 2026-12-28: tres sub-agentes murieron con más de 100 iteraciones hechas por un 429
que pedía esperar 18-22 s, y ningún provider esperaba.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from inaki.llm import http_client
from inaki.llm.anthropic import AnthropicProvider
from inaki.llm.base import ResolvedLLMConfig
from inaki.llm.custom import CustomProvider
from inaki.llm.deepseek import DeepSeekProvider
from inaki.llm.ollama import OllamaProvider
from inaki.llm.openai import OpenAIProvider
from inaki.shared.errors import LLMError
from inaki.shared.message import Message, Role

_SUBQ_BODY = {
    "error": {
        "message": "Rate limit reached (ITPM): Limit 5,000,000, Used 4,978,353, "
        "Requested 373,612. Please try again in 18s. See https://example.test/limits",
        "type": "rate_limit_error",
        "code": "rate_limit_exceeded",
    }
}
_OK = {
    "chat": {"choices": [{"message": {"content": "listo"}}]},
    "openai": {
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "listo"}]}]
    },
    "anthropic": {"content": [{"type": "text", "text": "listo"}], "stop_reason": "end_turn"},
    "ollama": {"message": {"content": "listo"}},
}


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """Esperas pedidas, sin esperar de verdad y sin el azar del jitter."""
    waited: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(http_client, "_sleep", fake_sleep)
    monkeypatch.setattr(http_client, "_jitter", lambda: 0.0)
    return waited


def _serve(monkeypatch, *responses: httpx.Response | Exception) -> list[httpx.Request]:
    """Sirve ``responses`` en orden (la última se repite) por un transporte falso."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        item = responses[min(len(requests), len(responses) - 1)]
        requests.append(request)
        if isinstance(item, Exception):
            raise item
        return httpx.Response(item.status_code, headers=item.headers, content=item.content)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    return requests


def _provider(cls):
    return cls(
        ResolvedLLMConfig(
            provider="p",
            model="m",
            temperature=1,
            max_tokens=100,
            api_key="k",
            base_url="https://llm.test/v1",
        )
    )


async def _ask(provider) -> str:
    return (await provider.complete([Message(role=Role.USER, content="hola")], "sys")).text


@pytest.mark.parametrize(
    ("cls", "ok"),
    [
        (CustomProvider, "chat"),
        (DeepSeekProvider, "chat"),
        (OpenAIProvider, "openai"),
        (AnthropicProvider, "anthropic"),
        (OllamaProvider, "ollama"),
    ],
)
async def test_every_provider_waits_what_the_server_asks(monkeypatch, sleeps, cls, ok) -> None:
    requests = _serve(
        monkeypatch, httpx.Response(429, json=_SUBQ_BODY), httpx.Response(200, json=_OK[ok])
    )

    assert await _ask(_provider(cls)) == "listo"

    assert len(requests) == 2
    assert sleeps == [18.0]


@pytest.mark.parametrize("status", [503, 529])
async def test_overloaded_server_is_retried_with_growing_waits(monkeypatch, sleeps, status) -> None:
    busy = httpx.Response(status, text="overloaded")
    _serve(monkeypatch, busy, busy, httpx.Response(200, json=_OK["chat"]))

    assert await _ask(_provider(CustomProvider)) == "listo"

    assert sleeps == [2.0, 4.0]


async def test_retry_after_header_wins_over_the_body(monkeypatch, sleeps) -> None:
    _serve(
        monkeypatch,
        httpx.Response(429, headers={"Retry-After": "7"}, json=_SUBQ_BODY),
        httpx.Response(200, json=_OK["chat"]),
    )

    await _ask(_provider(CustomProvider))

    assert sleeps == [7.0]


async def test_gives_up_with_status_and_wait_when_it_stays_saturated(monkeypatch, sleeps) -> None:
    _serve(monkeypatch, httpx.Response(429, json=_SUBQ_BODY))

    with pytest.raises(LLMError, match="Custom HTTP 429") as info:
        await _ask(_provider(CustomProvider))

    assert info.value.status_code == 429
    assert info.value.retry_after == 18.0
    assert sleeps and sum(sleeps) <= http_client.MAX_TOTAL_WAIT


async def test_does_not_wait_when_the_server_asks_for_too_long(monkeypatch, sleeps) -> None:
    requests = _serve(monkeypatch, httpx.Response(429, headers={"Retry-After": "3600"}))

    with pytest.raises(LLMError):
        await _ask(_provider(CustomProvider))

    assert len(requests) == 1 and sleeps == []


async def test_exhausted_quota_is_not_a_rate_limit(monkeypatch, sleeps) -> None:
    """OpenAI usa 429 también para "sin crédito": esperar no lo arregla."""
    requests = _serve(
        monkeypatch, httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
    )

    with pytest.raises(LLMError):
        await _ask(_provider(CustomProvider))

    assert len(requests) == 1 and sleeps == []


async def test_other_http_errors_still_fail_at_once(monkeypatch, sleeps) -> None:
    requests = _serve(monkeypatch, httpx.Response(400, text="bad request"))
    with pytest.raises(LLMError, match="Custom HTTP 400: bad request") as info:
        await _ask(_provider(CustomProvider))
    assert info.value.status_code == 400
    assert len(requests) == 1 and sleeps == []


async def test_a_timeout_is_not_retried(monkeypatch, sleeps) -> None:
    requests = _serve(monkeypatch, httpx.ReadTimeout(""))
    with pytest.raises(LLMError, match="ReadTimeout") as info:
        await _ask(_provider(CustomProvider))
    assert info.value.status_code is None
    assert len(requests) == 1 and sleeps == []


async def test_retry_log_does_not_carry_the_provider_body(monkeypatch, sleeps, caplog) -> None:
    _serve(monkeypatch, httpx.Response(429, json=_SUBQ_BODY), httpx.Response(200, json=_OK["chat"]))

    with caplog.at_level(logging.INFO):
        await _ask(_provider(CustomProvider))

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "429" in warnings[0] and "18" in warnings[0]
    assert "ITPM" not in caplog.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please try again in 18s.", 18.0),
        ("Please try again in 1.5s", 1.5),
        ("Please try again in 200ms", 0.2),
        ("Please try again in 1m30s", 90.0),
        ("Please try again in 2m", 120.0),
        ("Please try again in 2h", 7200.0),
        ("Please try again in 1h2m3.5s", 3723.5),
        ("Please try again later", None),
        ("", None),
    ],
)
def test_wait_is_read_from_the_body(text, expected) -> None:
    assert http_client.requested_wait(httpx.Response(429, text=text)) == expected


def test_wait_accepts_an_http_date() -> None:
    at = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
    wait = http_client.requested_wait(httpx.Response(429, headers={"Retry-After": at}))
    assert wait is not None and 25 <= wait <= 31
