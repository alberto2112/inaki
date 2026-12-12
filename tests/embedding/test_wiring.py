"""Tests de ``EmbeddingProviderFactory``: el provider inexistente es error del operador."""

from __future__ import annotations

import pytest

from inaki.config import EmbeddingConfig, ProviderConfig
from inaki.embedding.base import BaseEmbeddingProvider, ResolvedEmbeddingConfig
from inaki.embedding.wiring import EmbeddingProviderFactory
from inaki.shared.errors import ConfigError


def test_create_unknown_provider_is_config_error() -> None:
    """``ConfigError`` (no ``ValueError``): así ``config_boundary`` lo imprime como
    mensaje accionable en el arranque y en el reload, en vez de un traceback."""
    cfg = EmbeddingConfig(provider="no-existe")

    with pytest.raises(ConfigError) as exc_info:
        EmbeddingProviderFactory.create(cfg, providers={})

    message = str(exc_info.value)
    assert "no-existe" in message
    assert "Disponibles" in message


# ---------------------------------------------------------------------------
# verificar(embedding_cfg, providers) — la primera mitad de create, sin construir
# ---------------------------------------------------------------------------


class _ConstructionCountingEmbedding(BaseEmbeddingProvider):
    """Fake con creds que cuenta cuántas veces se lo instancia."""

    REQUIRES_CREDENTIALS = True
    constructions = 0

    def __init__(self, cfg: ResolvedEmbeddingConfig) -> None:
        type(self).constructions += 1
        super().__init__(cfg)

    async def embed_query(self, text: str) -> list[float]:
        raise NotImplementedError

    async def embed_passage(self, text: str) -> list[float]:
        raise NotImplementedError


class _EmbeddingLocal(_ConstructionCountingEmbedding):
    REQUIRES_CREDENTIALS = False


@pytest.fixture
def _registry(monkeypatch: pytest.MonkeyPatch) -> type[_ConstructionCountingEmbedding]:
    _ConstructionCountingEmbedding.constructions = 0
    monkeypatch.setattr(
        EmbeddingProviderFactory,
        "_registry",
        {"cuenta": _ConstructionCountingEmbedding, "local": _EmbeddingLocal},
    )
    monkeypatch.setattr(EmbeddingProviderFactory, "_load", classmethod(lambda cls: None))
    return _ConstructionCountingEmbedding


def test_verify_accepts_complete_config_and_returns_adapter_without_instantiating(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="cuenta")

    adapter = EmbeddingProviderFactory.verify(cfg, {"cuenta": ProviderConfig(api_key="K")})

    assert adapter is _ConstructionCountingEmbedding
    assert _registry.constructions == 0


def test_verify_accepts_local_adapter_without_entry_in_providers(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="local")

    assert EmbeddingProviderFactory.verify(cfg, providers={}) is _EmbeddingLocal


def test_verify_unknown_provider_is_config_error_with_available_ones(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="no-existe")

    with pytest.raises(ConfigError, match=r"'no-existe' no encontrado.*Disponibles.*cuenta"):
        EmbeddingProviderFactory.verify(cfg, providers={})


def test_verify_without_entry_and_adapter_requiring_creds_fails(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="cuenta")

    with pytest.raises(ConfigError, match="providers.cuenta"):
        EmbeddingProviderFactory.verify(cfg, providers={})

    assert _registry.constructions == 0


def test_verify_resolves_type_override_like_create(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="cuenta-work")
    providers = {"cuenta-work": ProviderConfig(type="cuenta", api_key="K2")}

    assert EmbeddingProviderFactory.verify(cfg, providers) is _ConstructionCountingEmbedding


def test_create_goes_through_verify_then_instantiates(
    _registry: type[_ConstructionCountingEmbedding], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un solo camino: lo que ``config_set`` verifica es lo que el arranque va a exigir."""
    calls: list[tuple[EmbeddingConfig, dict]] = []
    original = EmbeddingProviderFactory.verify

    def spy(embedding_cfg: EmbeddingConfig, providers: dict[str, ProviderConfig]):
        calls.append((embedding_cfg, providers))
        return original(embedding_cfg, providers)

    monkeypatch.setattr(EmbeddingProviderFactory, "verify", staticmethod(spy))
    cfg = EmbeddingConfig(provider="cuenta")
    providers = {"cuenta": ProviderConfig(api_key="K")}

    provider = EmbeddingProviderFactory.create(cfg, providers)

    assert calls == [(cfg, providers)]
    assert isinstance(provider, _ConstructionCountingEmbedding)
    assert _registry.constructions == 1


def test_create_of_local_adapter_without_entry_keeps_its_default_resolved(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="local")

    provider = EmbeddingProviderFactory.create(cfg, providers={})

    assert isinstance(provider, _EmbeddingLocal)
    assert provider._cfg.provider == "local"
    assert provider._cfg.api_key is None
    assert provider._cfg.model_dirname == cfg.model_dirname


def test_create_with_invalid_config_fails_before_instantiating(
    _registry: type[_ConstructionCountingEmbedding],
) -> None:
    cfg = EmbeddingConfig(provider="cuenta")

    with pytest.raises(ConfigError, match="providers.cuenta"):
        EmbeddingProviderFactory.create(cfg, providers={})

    assert _registry.constructions == 0
