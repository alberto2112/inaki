"""Guard de ``ShowEffectiveConfigUseCase`` — la config efectiva con su origen.

Dos garantías que no se negocian:

1. **Nunca filtra una credencial.** El output está pensado para pegarse en un
   issue; un secreto sale redactado aunque tenga valor.
2. **Responde qué falta.** Un secreto declarado por el schema y todavía vacío se
   reporta como pendiente — es la vista transversal de credenciales que se
   perdió al erradicar la ``SecretsPage``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from inaki.config.ports import LayerName
from inaki.config.use_cases.show_effective import (
    REDACTED,
    UNCONFIGURED,
    ShowEffectiveConfigUseCase,
)

_SECRETS = frozenset({"admin.auth_key", "providers.*.api_key", "channels.telegram.token"})


def _repo(global_data: dict, agent_data: dict | None = None) -> MagicMock:
    repo = MagicMock()

    def _read(layer: LayerName, agent_id: str | None = None) -> dict:
        if layer is LayerName.GLOBAL:
            return global_data
        return agent_data or {}

    repo.read_layer.side_effect = _read
    return repo


def _uc(
    global_data: dict, agent_data: dict | None = None, defaults: dict[str, Any] | None = None
) -> ShowEffectiveConfigUseCase:
    return ShowEffectiveConfigUseCase(
        repo=_repo(global_data, agent_data),
        defaults=defaults or {},
        secret_paths=_SECRETS,
    )


def _by_path(view: Any) -> dict[str, Any]:
    return {c.path: c for c in view.fields}


# ---------------------------------------------------------------------------
# Origen de cada valor
# ---------------------------------------------------------------------------


def test_schema_default_appears_even_if_in_no_yaml() -> None:
    """Sin esta capa el dump mostraría lo escrito, no lo que el runtime usa."""
    view = _uc({}, defaults={"llm": {"temperature": 0.7}}).execute()

    field = _by_path(view)["llm.temperature"]
    assert field.value == 0.7
    assert field.source == "default"


def test_global_overrides_default() -> None:
    view = _uc({"llm": {"temperature": 0.3}}, defaults={"llm": {"temperature": 0.7}}).execute()

    field = _by_path(view)["llm.temperature"]
    assert field.value == 0.3
    assert field.source == "global"


def test_agent_overrides_global_and_undeclared_is_inherited() -> None:
    view = _uc(
        {"llm": {"provider": "groq", "model": "base"}},
        {"llm": {"model": "propio"}},
    ).execute("dev")

    fields = _by_path(view)
    assert (fields["llm.model"].value, fields["llm.model"].source) == ("propio", "agent")
    assert (fields["llm.provider"].value, fields["llm.provider"].source) == ("groq", "global")


def test_without_agent_agent_layer_is_not_read() -> None:
    uc = _uc({"app": {"name": "I"}}, {"app": {"name": "NO"}})

    view = uc.execute()

    assert _by_path(view)["app.name"].value == "I"


# ---------------------------------------------------------------------------
# Redacción — nunca filtra
# ---------------------------------------------------------------------------


def test_secret_with_value_comes_out_redacted() -> None:
    view = _uc({"admin": {"auth_key": "clave-real-123"}}).execute()

    field = _by_path(view)["admin.auth_key"]
    assert field.value == REDACTED
    assert field.is_secret and field.configured


def test_no_secret_value_appears_in_dump() -> None:
    """Barrido: el valor real no debe estar en NINGÚN campo del resultado."""
    view = _uc(
        {
            "admin": {"auth_key": "clave-real-123"},
            "providers": {"groq": {"api_key": "gsk-secreta"}},
        },
        {"channels": {"telegram": {"token": "123:TOKEN"}}},
    ).execute("dev")

    dump = " ".join(str(c.value) for c in view.fields)
    for secret in ("clave-real-123", "gsk-secreta", "123:TOKEN"):
        assert secret not in dump


def test_wildcard_covers_operator_keyed_dicts() -> None:
    """``providers.<clave>.api_key``: la clave la pone el operador, no el schema."""
    view = _uc({"providers": {"groq": {"api_key": "x"}, "openai": {"api_key": "y"}}}).execute()

    fields = _by_path(view)
    assert fields["providers.groq.api_key"].value == REDACTED
    assert fields["providers.openai.api_key"].value == REDACTED


def test_non_secret_field_in_same_block_is_shown_whole() -> None:
    view = _uc({"providers": {"groq": {"api_key": "x", "base_url": "https://api.groq.com"}}})

    fields = _by_path(view.execute())
    assert fields["providers.groq.base_url"].value == "https://api.groq.com"


# ---------------------------------------------------------------------------
# Vista transversal — qué credencial falta
# ---------------------------------------------------------------------------


def test_declared_but_empty_secret_is_reported_pending() -> None:
    view = _uc({"providers": {"openai": {}}}).execute()

    field = _by_path(view)["providers.openai.api_key"]
    assert field.value == UNCONFIGURED
    assert field.is_secret and not field.configured


def test_pending_not_reported_for_undeclared_sections() -> None:
    """Listar el token de un canal que nadie configuró es ruido, no información."""
    view = _uc({"app": {"name": "I"}}).execute()

    assert "channels.telegram.token" not in _by_path(view)


def test_secrets_filters_only_credentials() -> None:
    view = _uc(
        {"app": {"name": "I"}, "admin": {"auth_key": "k"}, "providers": {"groq": {}}}
    ).execute()

    paths = {c.path for c in view.secrets()}
    assert paths == {"admin.auth_key", "providers.groq.api_key"}


def test_cross_view_distinguishes_set_from_pending() -> None:
    view = _uc({"admin": {"auth_key": "k"}, "providers": {"groq": {}}}).execute()

    status = {c.path: c.configured for c in view.secrets()}
    assert status == {"admin.auth_key": True, "providers.groq.api_key": False}


# ---------------------------------------------------------------------------
# Forma del resultado
# ---------------------------------------------------------------------------


def test_fields_come_out_sorted_by_path() -> None:
    view = _uc({"zeta": {"b": 1}, "alfa": {"a": 2}}).execute()

    paths = [c.path for c in view.fields]
    assert paths == sorted(paths)


def test_declared_empty_block_is_a_visible_leaf() -> None:
    """``groups: {}`` es una decisión del operador y tiene que verse."""
    view = _uc({"channels": {"telegram": {"groups": {}}}}).execute()

    assert _by_path(view)["channels.telegram.groups"].value == {}


def test_nonexistent_agent_raises_error_instead_of_global_view() -> None:
    """Un id con typo devolvía la vista global-only en silencio: diagnóstico
    convincente y equivocado."""
    import pytest

    from inaki.shared.errors import AgentNotFoundError

    repo = _repo({"app": {"name": "I"}})
    repo.layer_exists.return_value = False
    uc = ShowEffectiveConfigUseCase(repo=repo, defaults={}, secret_paths=_SECRETS)

    with pytest.raises(AgentNotFoundError, match="fantasma"):
        uc.execute("fantasma")


def test_sub_agent_can_also_be_shown() -> None:
    from inaki.config.ports import LayerName

    repo = _repo({"llm": {"model": "base"}}, {"llm": {"model": "del-sub"}})
    repo.layer_exists.side_effect = lambda layer, agent_id=None: layer is LayerName.SUB_AGENT
    uc = ShowEffectiveConfigUseCase(repo=repo, defaults={}, secret_paths=_SECRETS)

    view = uc.execute("memory_extractor")

    assert _by_path(view)["llm.model"].value == "del-sub"


def test_name_based_safety_net_redacts_credentials_outside_schema() -> None:
    """`config show` es la herramienta de diagnóstico cuando el arranque aborta:
    justo ahí la config trae shapes viejos o bloques varados que los paths del
    schema no cubren. Sin la red por nombre, esas credenciales saldrían en claro
    en el momento de pegar el output en un issue."""
    view = _uc(
        {
            "llm": {"api_key": "sk-LEGACY"},
            "tool_config": {"gsn": {"password": "PLANO", "username": "alberto"}},
            "servicio": {"access_token": "tok-X"},
        }
    ).execute()

    fields = _by_path(view)
    assert fields["llm.api_key"].value == REDACTED
    assert fields["tool_config.gsn.password"].value == REDACTED
    assert fields["servicio.access_token"].value == REDACTED
    assert fields["tool_config.gsn.username"].value == "alberto", "no sobre-redactar"
