"""Tests de LLMProviderFactory — ``create(llm_cfg, providers)``.

``create`` es el ÚNICO camino de construcción: resuelve el adapter por el
``type`` de la entrada (o la key) y las creds desde el registry según
``llm_cfg.provider``. Lo usan el LLM del agente, los sub-agentes y
``memories.llm``. El segundo camino (``create_from_resolved``) se retiró
porque perdía el ``type``.

La API vieja ``create_from_llm_config(cfg)`` fue removida — las creds ya no
viven en ``LLMConfig``.
"""

from __future__ import annotations

import pytest

from inaki.llm.base import BaseLLMProvider, ResolvedLLMConfig
from inaki.config import (
    LLMConfig,
    ProviderConfig,
)
from inaki.shared.errors import ConfigError
from inaki.llm.wiring import LLMProviderFactory


class _FakeProvider(BaseLLMProvider):
    """Provider fake que exige creds — default de ``BaseLLMProvider``."""

    REQUIRES_CREDENTIALS = True

    def __init__(self, cfg: ResolvedLLMConfig) -> None:
        self.cfg = cfg

    async def complete(self, messages, system_prompt, tools=None):  # type: ignore[override]
        raise NotImplementedError

    async def stream(self, messages, system_prompt):  # type: ignore[override]
        raise NotImplementedError
        yield  # pragma: no cover


class _FakeLocalProvider(BaseLLMProvider):
    """Provider fake que NO exige creds (modelo local)."""

    REQUIRES_CREDENTIALS = False

    def __init__(self, cfg: ResolvedLLMConfig) -> None:
        self.cfg = cfg

    async def complete(self, messages, system_prompt, tools=None):  # type: ignore[override]
        raise NotImplementedError

    async def stream(self, messages, system_prompt):  # type: ignore[override]
        raise NotImplementedError
        yield  # pragma: no cover


@pytest.fixture(autouse=True)
def _reset_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Aísla cada test: registry controlado, sin reescanear módulos."""
    monkeypatch.setattr(
        LLMProviderFactory,
        "_registry",
        {"fake": _FakeProvider, "fake-local": _FakeLocalProvider},
    )
    monkeypatch.setattr(LLMProviderFactory, "_load", classmethod(lambda cls: None))


# ---------------------------------------------------------------------------
# create(llm_cfg, providers)
# ---------------------------------------------------------------------------


def test_create_resolves_registry_creds() -> None:
    cfg = LLMConfig(provider="fake", model="m")
    providers = {"fake": ProviderConfig(api_key="K", base_url="https://x.y")}

    provider = LLMProviderFactory.create(cfg, providers)

    assert isinstance(provider, _FakeProvider)
    assert provider.cfg.provider == "fake"
    assert provider.cfg.model == "m"
    assert provider.cfg.api_key == "K"
    assert provider.cfg.base_url == "https://x.y"


def test_create_without_registry_entry_and_provider_requires_creds_fails() -> None:
    """Provider con ``REQUIRES_CREDENTIALS=True`` y sin entrada en el registry → ConfigError."""
    cfg = LLMConfig(provider="fake", model="m")

    with pytest.raises(ConfigError) as exc_info:
        LLMProviderFactory.create(cfg, providers={})

    message = str(exc_info.value)
    assert "fake" in message
    assert "credenciales" in message.lower() or "providers.fake" in message


def test_create_without_registry_entry_for_local_provider_is_ok() -> None:
    """Provider con ``REQUIRES_CREDENTIALS=False`` arranca sin entry en providers."""
    cfg = LLMConfig(provider="fake-local", model="m")

    provider = LLMProviderFactory.create(cfg, providers={})

    assert isinstance(provider, _FakeLocalProvider)
    assert provider.cfg.api_key is None


def test_create_unknown_provider_fails() -> None:
    """Es un error del operador (``ConfigError``): así ``config_boundary`` lo
    imprime como mensaje accionable en vez de un traceback."""
    cfg = LLMConfig(provider="no-existe", model="m")

    with pytest.raises(ConfigError) as exc_info:
        LLMProviderFactory.create(cfg, providers={})

    message = str(exc_info.value)
    assert "no-existe" in message
    assert "Disponibles" in message
    assert "fake" in message


def test_create_resolves_type_override_from_provider_config() -> None:
    """Una entry con ``type`` explícito permite múltiples claves del mismo adapter."""
    cfg = LLMConfig(provider="fake-work", model="m")
    providers = {"fake-work": ProviderConfig(type="fake", api_key="K2")}

    provider = LLMProviderFactory.create(cfg, providers)

    assert isinstance(provider, _FakeProvider)
    assert provider.cfg.api_key == "K2"
    # La key del registry (el provider que pedía el usuario) se preserva en el resolved.
    assert provider.cfg.provider == "fake-work"


def test_create_entry_without_api_key_and_provider_requires_creds_fails() -> None:
    """La entrada existe pero sin ``api_key`` → ``ConfigError`` que nombra la
    entrada, no un error del adapter: así lo ataja el borde de config."""
    cfg = LLMConfig(provider="fake-work", model="m")
    providers = {"fake-work": ProviderConfig(type="fake", base_url="https://x.y")}

    with pytest.raises(ConfigError) as exc_info:
        LLMProviderFactory.create(cfg, providers)

    assert "providers.fake-work" in str(exc_info.value)
    assert "api_key" in str(exc_info.value)


def test_create_entry_without_api_key_for_local_provider_is_ok() -> None:
    """Un adapter local (``REQUIRES_CREDENTIALS=False``) acepta una entrada que
    solo aporta ``base_url``."""
    cfg = LLMConfig(provider="fake-local", model="m")
    providers = {"fake-local": ProviderConfig(base_url="http://lan:8080/v1")}

    provider = LLMProviderFactory.create(cfg, providers)

    assert isinstance(provider, _FakeLocalProvider)
    assert provider.cfg.base_url == "http://lan:8080/v1"


# ---------------------------------------------------------------------------
# verificar(llm_cfg, providers) — la primera mitad de create, sin construir
# ---------------------------------------------------------------------------


class _ProviderCountingConstructions(_FakeProvider):
    """Fake que cuenta cuántas veces se lo instancia: ``verify`` no debe construir."""

    constructions = 0

    def __init__(self, cfg: ResolvedLLMConfig) -> None:
        type(self).constructions += 1
        super().__init__(cfg)


@pytest.fixture
def _counter(monkeypatch: pytest.MonkeyPatch) -> type[_ProviderCountingConstructions]:
    _ProviderCountingConstructions.constructions = 0
    monkeypatch.setattr(
        LLMProviderFactory,
        "_registry",
        {"cuenta": _ProviderCountingConstructions, "fake-local": _FakeLocalProvider},
    )
    return _ProviderCountingConstructions


def test_verify_accepts_complete_config_and_returns_adapter_without_instantiating(
    _counter: type[_ProviderCountingConstructions],
) -> None:
    cfg = LLMConfig(provider="cuenta", model="m")

    adapter = LLMProviderFactory.verify(cfg, {"cuenta": ProviderConfig(api_key="K")})

    assert adapter is _ProviderCountingConstructions
    assert _counter.constructions == 0


def test_verify_accepts_local_adapter_without_entry_in_providers() -> None:
    cfg = LLMConfig(provider="fake-local", model="m")

    assert LLMProviderFactory.verify(cfg, providers={}) is _FakeLocalProvider


def test_verify_unknown_provider_is_config_error_with_available_ones() -> None:
    cfg = LLMConfig(provider="no-existe", model="m")

    with pytest.raises(ConfigError, match=r"'no-existe' no encontrado.*Disponibles.*fake"):
        LLMProviderFactory.verify(cfg, providers={})


def test_verify_without_entry_and_adapter_requiring_creds_fails(
    _counter: type[_ProviderCountingConstructions],
) -> None:
    cfg = LLMConfig(provider="cuenta", model="m")

    with pytest.raises(ConfigError, match="providers.cuenta"):
        LLMProviderFactory.verify(cfg, providers={})

    assert _counter.constructions == 0


def test_verify_entry_without_api_key_and_adapter_requires_creds_fails(
    _counter: type[_ProviderCountingConstructions],
) -> None:
    cfg = LLMConfig(provider="cuenta-work", model="m")
    providers = {"cuenta-work": ProviderConfig(type="cuenta", base_url="https://x.y")}

    with pytest.raises(ConfigError, match=r"providers.cuenta-work.*api_key"):
        LLMProviderFactory.verify(cfg, providers)

    assert _counter.constructions == 0


def test_verify_resolves_type_override_like_create(
    _counter: type[_ProviderCountingConstructions],
) -> None:
    cfg = LLMConfig(provider="cuenta-work", model="m")
    providers = {"cuenta-work": ProviderConfig(type="cuenta", api_key="K2")}

    assert LLMProviderFactory.verify(cfg, providers) is _ProviderCountingConstructions


def test_create_goes_through_verify_then_instantiates(
    _counter: type[_ProviderCountingConstructions], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un solo camino: lo que ``config_set`` verifica es lo que el arranque va a exigir."""
    calls: list[tuple[LLMConfig, dict]] = []
    original = LLMProviderFactory.verify

    def spy(llm_cfg: LLMConfig, providers: dict[str, ProviderConfig]):
        calls.append((llm_cfg, providers))
        return original(llm_cfg, providers)

    monkeypatch.setattr(LLMProviderFactory, "verify", staticmethod(spy))
    cfg = LLMConfig(provider="cuenta", model="m")
    providers = {"cuenta": ProviderConfig(api_key="K")}

    provider = LLMProviderFactory.create(cfg, providers)

    assert calls == [(cfg, providers)]
    assert isinstance(provider, _ProviderCountingConstructions)
    assert _counter.constructions == 1


def test_create_with_invalid_config_fails_in_verify_before_instantiating(
    _counter: type[_ProviderCountingConstructions],
) -> None:
    cfg = LLMConfig(provider="cuenta", model="m")

    with pytest.raises(ConfigError, match="providers.cuenta"):
        LLMProviderFactory.create(cfg, providers={})

    assert _counter.constructions == 0
