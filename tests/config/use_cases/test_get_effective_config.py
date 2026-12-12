"""Tests unitarios para GetEffectiveConfigUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.config.ports import LayerName
from inaki.config.use_cases.get_effective_config import GetEffectiveConfigUseCase, FieldOrigin


def _repo_with_layers(layers: dict[tuple, dict]) -> MagicMock:
    """Genera un mock que devuelve datos por (layer, agent_id)."""
    from unittest.mock import MagicMock

    from inaki.config.ports import IConfigRepository

    repo = MagicMock(spec=IConfigRepository)

    def read_layer(layer: LayerName, agent_id: str | None = None) -> dict:
        return layers.get((layer, agent_id), {})

    repo.read_layer.side_effect = read_layer
    return repo


# ---------------------------------------------------------------------------
# Solo capa global (sin agente)
# ---------------------------------------------------------------------------


def test_global_only_without_agent() -> None:
    """Un campo definido solo en global → origen 'global'."""
    repo = _repo_with_layers(
        {
            (LayerName.GLOBAL, None): {"llm": {"model": "claude-3"}},
        }
    )
    uc = GetEffectiveConfigUseCase(repo)
    result = uc.execute(agent_id=None)

    assert result.data["llm"]["model"] == "claude-3"
    assert result.sources["llm.model"] == FieldOrigin(layer="global")


def test_global_credentials_have_global_origin() -> None:
    """La api_key de un provider vive en global.yaml → origen 'global'.

    Antes había una capa ``global.secrets`` que la pisaba; ahora la credencial
    es un campo más de la capa global.
    """
    repo = _repo_with_layers(
        {
            (LayerName.GLOBAL, None): {"providers": {"groq": {"api_key": "gsk_secret"}}},
        }
    )
    uc = GetEffectiveConfigUseCase(repo)
    result = uc.execute(agent_id=None)

    assert result.data["providers"]["groq"]["api_key"] == "gsk_secret"
    assert result.sources["providers.groq.api_key"] == FieldOrigin(layer="global")


def test_empty_layer_ignored() -> None:
    """Si una capa devuelve dict vacío, no rompe el merge."""
    repo = _repo_with_layers(
        {
            (LayerName.GLOBAL, None): {"app": {"name": "Inaki"}},
            (LayerName.AGENT, "dev"): {},
        }
    )
    uc = GetEffectiveConfigUseCase(repo)
    result = uc.execute(agent_id="dev")

    assert result.data["app"]["name"] == "Inaki"


# ---------------------------------------------------------------------------
# Con agente
# ---------------------------------------------------------------------------


def test_agent_overrides_global() -> None:
    """Un campo en la capa agent pisa al de global → origen 'agent'."""
    repo = _repo_with_layers(
        {
            (LayerName.GLOBAL, None): {"llm": {"model": "default-model", "temperature": 0.7}},
            (LayerName.AGENT, "dev"): {"llm": {"model": "agente-model"}},
        }
    )
    uc = GetEffectiveConfigUseCase(repo)
    result = uc.execute(agent_id="dev")

    # El agente pisa el modelo
    assert result.data["llm"]["model"] == "agente-model"
    assert result.sources["llm.model"] == FieldOrigin(layer="agent")
    # La temperatura viene de global (no la pisó el agente)
    assert result.data["llm"]["temperature"] == 0.7


def test_agent_credentials_have_agent_origin() -> None:
    """El token del canal vive en agents/{id}.yaml → origen 'agent'.

    Antes había una capa ``agent.secrets`` con mayor prioridad; ahora la
    credencial es un campo más de la capa del agente.
    """
    repo = _repo_with_layers(
        {
            (LayerName.GLOBAL, None): {},
            (LayerName.AGENT, "dev"): {"channels": {"telegram": {"token": "secret-token"}}},
        }
    )
    uc = GetEffectiveConfigUseCase(repo)
    result = uc.execute(agent_id="dev")

    assert result.data["channels"]["telegram"]["token"] == "secret-token"
    assert result.sources["channels.telegram.token"] == FieldOrigin(layer="agent")


def test_layer_chain_is_global_and_agent() -> None:
    """Con agent_id, la cadena leída es exactamente global → agent."""
    repo = _repo_with_layers({})
    uc = GetEffectiveConfigUseCase(repo)
    uc.execute(agent_id="dev")

    calls = [call[0][0] for call in repo.read_layer.call_args_list]
    assert calls == [LayerName.GLOBAL, LayerName.AGENT]


def test_without_agent_does_not_read_agent_layers() -> None:
    """Con agent_id=None, no se llaman las capas de agente."""
    from unittest.mock import MagicMock

    from inaki.config.ports import IConfigRepository

    repo = MagicMock(spec=IConfigRepository)
    repo.read_layer.return_value = {}

    uc = GetEffectiveConfigUseCase(repo)
    uc.execute(agent_id=None)

    # Solo debe haberse llamado la capa global
    calls = [call[0][0] for call in repo.read_layer.call_args_list]
    assert calls == [LayerName.GLOBAL]
    assert LayerName.AGENT not in calls
