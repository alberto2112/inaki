"""Guard de ``RuntimeConfigUseCase`` — la config que el proceso tiene cargada.

Tres garantías, y ninguna se negocia:

1. **El valor sale de memoria, no del disco.** Es la razón de existir de esta
   vista frente a ``ShowEffectiveConfigUseCase``: entre lo escrito y lo cargado
   hay un reinicio, y el schema además coerce valores al validar.
2. **Nunca filtra una credencial.** El secreto se descarta al CONSTRUIR: no
   está en el snapshot, así que no hay bandera ni bug que pueda revelarlo.
3. **Sabe decir "no sé".** Un path inexistente devuelve ``None`` y nombra
   vecinos, en vez de dejar que quien pregunta invente el valor que falta.
"""

from __future__ import annotations

from inaki.config.use_cases.runtime_config import (
    ORIGIN_UNKNOWN,
    REDACTED,
    UNCONFIGURED,
    RuntimeConfigUseCase,
)

_SECRETS = frozenset({"admin.auth_key", "providers.*.api_key"})


def _uc(memory: dict, sources: dict[str, str] | None = None) -> RuntimeConfigUseCase:
    return RuntimeConfigUseCase(
        in_memory_config=memory,
        sources=sources,
        secret_paths=_SECRETS,
    )


def test_value_is_the_in_memory_one_even_if_origin_comes_from_disk() -> None:
    """El snapshot manda sobre el mapa de capas.

    Es el caso de la coerción del schema: en disco está escrito ``~/.inaki/ext``
    y en memoria vive ya resuelto. La tool tiene que contestar lo segundo — es
    lo que el proceso usa.
    """
    uc = _uc({"app": {"ext_dirs": "/home/pi/.inaki/ext"}}, {"app.ext_dirs": "global"})

    field = uc.get("app.ext_dirs")

    assert field is not None
    assert field.value == "/home/pi/.inaki/ext"
    assert field.source == "global"


def test_secret_with_value_comes_out_redacted() -> None:
    uc = _uc({"providers": {"openai": {"api_key": "sk-real"}}})

    field = uc.get("providers.openai.api_key")

    assert field is not None
    assert field.is_secret
    assert field.value == REDACTED


def test_empty_secret_is_reported_as_pending() -> None:
    uc = _uc({"admin": {"auth_key": ""}})

    field = uc.get("admin.auth_key")

    assert field is not None
    assert field.value == UNCONFIGURED


def test_real_secret_value_is_left_nowhere() -> None:
    """La redacción es al construir, no al consultar.

    Si el valor real sobreviviera en el snapshot, cualquier bug futuro que
    formatee de más lo filtraría. Barremos TODOS los campos, no solo el
    consultado.
    """
    uc = _uc({"providers": {"openai": {"api_key": "sk-no-debe-aparecer"}}})

    all_items = repr([(c.path, c.value) for c in uc.list_items()])

    assert "sk-no-debe-aparecer" not in all_items


def test_credential_like_field_is_redacted_without_being_in_schema() -> None:
    """La red por nombre: ``token`` no está en ``_SECRETS`` y se redacta igual.

    Cubre la config con shapes viejos o claves en el nivel equivocado, que es
    justo cuando alguien pregunta por su config.
    """
    uc = _uc({"channels": {"telegram": {"token": "123:ABC"}}})

    field = uc.get("channels.telegram.token")

    assert field is not None
    assert field.is_secret
    assert field.value == REDACTED


def test_without_origin_map_field_says_unknown_and_does_not_invent_default() -> None:
    uc = _uc({"llm": {"model": "gpt-4o"}}, sources={})

    field = uc.get("llm.model")

    assert field is not None
    assert field.source == ORIGIN_UNKNOWN


def test_nonexistent_path_returns_none() -> None:
    uc = _uc({"llm": {"model": "gpt-4o"}})

    assert uc.get("llm.modelo") is None


def test_list_by_prefix_returns_subtree_and_nothing_else() -> None:
    uc = _uc({"llm": {"model": "x", "temperature": 0.5}, "tools": {"pinned": []}})

    paths = [c.path for c in uc.list_items("llm")]

    assert paths == ["llm.model", "llm.temperature"]


def test_list_prefix_that_is_leaf_returns_that_field() -> None:
    """Pedir el subárbol de algo que no lo es no es un error."""
    uc = _uc({"llm": {"model": "x", "temperature": 0.5}})

    assert [c.path for c in uc.list_items("llm.model")] == ["llm.model"]


def test_list_nonexistent_prefix_returns_empty() -> None:
    uc = _uc({"llm": {"model": "x"}})

    assert uc.list_items("inventado") == []


def test_list_without_prefix_returns_all_sorted() -> None:
    uc = _uc({"tools": {"pinned": []}, "llm": {"model": "x"}})

    assert [c.path for c in uc.list_items()] == ["llm.model", "tools.pinned"]


def test_suggestions_prioritize_siblings_of_requested_path() -> None:
    uc = _uc({"llm": {"model": "x", "temperature": 0.5}, "memories": {"db_filename": "m.db"}})

    assert uc.suggestions("llm.modelo") == ["llm.model", "llm.temperature"]


def test_suggestions_fall_back_to_typographic_similarity_when_no_siblings() -> None:
    uc = _uc({"memories": {"db_filename": "m.db"}})

    assert "memories.db_filename" in uc.suggestions("memories")


def test_empty_dict_is_a_leaf_and_is_reported() -> None:
    """Declarar ``groups: {}`` es una decisión del operador y tiene que verse."""
    uc = _uc({"channels": {"groups": {}}})

    field = uc.get("channels.groups")

    assert field is not None
    assert field.value == {}


# ---------------------------------------------------------------------------
# Origen ``runtime`` (config-set-efimero)
# ---------------------------------------------------------------------------


def _uc_runtime(
    memory: dict, paths_runtime: frozenset[str], sources: dict[str, str] | None = None
) -> RuntimeConfigUseCase:
    return RuntimeConfigUseCase(
        in_memory_config=memory,
        sources=sources,
        secret_paths=_SECRETS,
        paths_runtime=paths_runtime,
    )


def test_path_overridden_in_runtime_reports_runtime_origin_and_overrides_disk_one() -> None:
    uc = _uc_runtime(
        {"llm": {"model": "gpt-5-mini", "temperature": 0.7}},
        frozenset({"llm.model"}),
        {"llm.model": "agent", "llm.temperature": "global"},
    )

    overridden = uc.get("llm.model")
    intact = uc.get("llm.temperature")

    assert overridden is not None and intact is not None
    assert overridden.value == "gpt-5-mini"  # el valor sigue saliendo del snapshot
    assert overridden.source == "runtime"
    assert intact.source == "global"  # lo que no se pisó conserva el origen de disco


def test_descendants_of_runtime_path_are_also_runtime() -> None:
    uc = _uc_runtime(
        {"memories": {"consolidation": {"enabled": False, "schedule": "0 4 * * *"}}},
        frozenset({"memories.consolidation"}),
        {
            "memories.consolidation.enabled": "agent",
            "memories.consolidation.schedule": "agent",
        },
    )

    fields = uc.list_items("memories.consolidation")

    assert [c.path for c in fields] == [
        "memories.consolidation.enabled",
        "memories.consolidation.schedule",
    ]
    assert [c.source for c in fields] == ["runtime", "runtime"]


def test_text_prefix_is_not_a_descendant() -> None:
    """``llm.model_extra`` no está DEBAJO de ``llm.model``: solo comparte letras."""
    uc = _uc_runtime(
        {"llm": {"model": "a", "model_extra": "b"}},
        frozenset({"llm.model"}),
        {"llm.model": "agent", "llm.model_extra": "agent"},
    )

    assert uc.get("llm.model").source == "runtime"  # type: ignore[union-attr]
    assert uc.get("llm.model_extra").source == "agent"  # type: ignore[union-attr]


def test_without_runtime_paths_behavior_is_unchanged() -> None:
    memory = {"llm": {"model": "gpt-4o"}}
    sources = {"llm.model": "agent"}

    with_ = _uc_runtime(memory, frozenset(), sources).get("llm.model")
    without = _uc(memory, sources).get("llm.model")

    assert with_ == without
    assert without is not None and without.source == "agent"


def test_runtime_origin_does_not_reveal_a_secret() -> None:
    """Por más que un path secreto figure como pisado, el valor sigue redactado."""
    uc = _uc_runtime(
        {"providers": {"openai": {"api_key": "sk-real"}}},
        frozenset({"providers.openai.api_key"}),
    )

    field = uc.get("providers.openai.api_key")

    assert field is not None
    assert field.value == REDACTED
    assert field.source == "runtime"
