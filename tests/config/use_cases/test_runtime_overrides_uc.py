"""``ManageOverridesUseCase.set`` — validar, decidir y comprometer un override de runtime.

El use case no conoce el loader ni los adapters: recibe ``validate`` (un callable que
devuelve la config efectiva del agente como dict anidado, o levanta) y ``fixed_paths``.
Acá ``validate`` es una simulación fiel del merge: base ⊕ capa global ⊕ capa del agente,
con el store REAL.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from inaki.config.introspection import paths_fixed_at_runtime
from inaki.config.merge import deep_merge
from inaki.config.runtime_overrides import OverrideEntry, RuntimeOverrides
from inaki.config.use_cases.runtime_overrides import (
    SetStatus,
    ManageOverridesUseCase,
    RejectionReason,
)
from inaki.shared.errors import ConfigError

AGENT = "anacleto"

BASE = {
    "llm": {"model": "a", "temperature": 0.7, "provider": "openai"},
    "tools": {"pinned": ["delegate"], "semantic_routing_top_k": 5},
    "memories": {"consolidation": {"enabled": True, "schedule": "0 3 * * *"}},
    "user": {"timezone": "UTC"},
    "embedding": {"model_dirname": "e5"},
    "providers": {"openai": {"api_key": "sk-x", "base_url": "https://api.openai.com"}},
}

FIXED = frozenset(
    {
        "embedding",
        "embedding.model_dirname",
        "providers",
        "providers.*",
        "providers.*.api_key",
        "providers.*.base_url",
        "system_prompt",
    }
)


class FakeReloader:
    """Cumple ``IReloadRequester``: registra los pedidos y expone el modo."""

    def __init__(self, mode=None) -> None:
        self.mode = mode
        self.requested = 0

    def was_triggered(self) -> bool:
        return self.mode is not None

    def request_reload_to_apply(self) -> None:
        self.requested += 1
        if self.mode is None:
            self.mode = "aplicar"


def _effective(candidate: RuntimeOverrides) -> dict:
    return deep_merge(deep_merge(BASE, candidate.global_layer()), candidate.agent_layer(AGENT))


def _uc(
    store: RuntimeOverrides | None = None,
    reloader: FakeReloader | None = None,
    validate=_effective,
    fixed: frozenset[str] = FIXED,
) -> tuple[ManageOverridesUseCase, RuntimeOverrides, FakeReloader]:
    store = store if store is not None else RuntimeOverrides()
    reloader = reloader if reloader is not None else FakeReloader()
    uc = ManageOverridesUseCase(
        agent_id=AGENT, overrides=store, reloader=reloader, validate=validate, fixed_paths=fixed
    )
    return uc, store, reloader


def _rejected(result, reason: RejectionReason) -> None:
    assert result.status is SetStatus.REJECTED
    assert result.reason is reason


# -- aceptación ---------------------------------------------------------------


def test_valid_set_is_saved_requests_reload_and_reports_previous_value():
    uc, store, reloader = _uc()

    r = uc.set("llm.model", "gpt-5-mini")

    assert r.status is SetStatus.ACCEPTED
    assert (r.path, r.value, r.previous) == ("llm.model", "gpt-5-mini", "a")
    assert store.paths_runtime(AGENT) == {"llm.model"}
    assert reloader.requested == 1


def test_global_only_field_goes_to_global_layer_and_is_recorded():
    uc, store, reloader = _uc()

    r = uc.set("user.timezone", "America/Montevideo")

    assert r.status is SetStatus.ACCEPTED
    assert store.global_layer() == {"user": {"timezone": "America/Montevideo"}}
    assert store.agent_layer(AGENT) == {}
    assert reloader.requested == 1


def test_dict_merges_only_given_keys_and_list_replaces():
    uc, store, _ = _uc()

    uc.set("memories.consolidation", {"enabled": False})
    uc.set("tools.pinned", ["memory"])

    effective = _effective(store)
    assert effective["memories"]["consolidation"] == {"enabled": False, "schedule": "0 3 * * *"}
    assert effective["tools"]["pinned"] == ["memory"]


def test_dict_reports_only_requested_keys_not_whole_block():
    """``/model <provider> <modelo>`` hace ``set llm {provider, model}``: la confirmación
    no arrastra la temperatura que nadie tocó."""
    uc, store, reloader = _uc()

    r = uc.set("llm", {"provider": "anthropic", "model": "claude"})

    assert r.status is SetStatus.ACCEPTED
    assert r.value == {"provider": "anthropic", "model": "claude"}
    assert r.previous == {"provider": "openai", "model": "a"}
    assert _effective(store)["llm"] == {
        "provider": "anthropic",
        "model": "claude",
        "temperature": 0.7,
    }
    assert reloader.requested == 1


def test_reported_value_is_the_validated_not_the_requested():
    def validate(candidate):
        effective = _effective(candidate)
        effective["llm"]["temperature"] = float(effective["llm"]["temperature"])  # coerción
        return effective

    uc, _, _ = _uc(validate=validate)

    r = uc.set("llm.temperature", "0.3")

    assert r.value == 0.3 and r.previous == 0.7


def test_two_consecutive_sets_stack_and_request_reload_each_time():
    uc, store, reloader = _uc()

    uc.set("llm.model", "x")
    r = uc.set("llm.temperature", 0.3)

    assert r.status is SetStatus.ACCEPTED
    assert store.paths_runtime(AGENT) == {"llm.model", "llm.temperature"}
    assert reloader.requested == 2


# -- aviso pendiente -----------------------------------------------------------


def test_with_origin_chat_registers_warning_with_the_change():
    uc, store, _ = _uc()

    uc.set("llm.model", "gpt-5-mini", warning_for=("telegram", "123"))

    (warning,) = store.take_warnings()
    assert (warning.agent_id, warning.channel, warning.chat_id) == (AGENT, "telegram", "123")
    assert "llm.model" in warning.text and "'gpt-5-mini'" in warning.text


def test_without_origin_chat_there_is_no_warning():
    uc, store, _ = _uc()

    uc.set("llm.model", "gpt-5-mini")

    assert store.take_warnings() == []


def test_two_sets_from_same_chat_leave_two_warnings():
    uc, store, _ = _uc()

    uc.set("llm.model", "x", warning_for=("telegram", "123"))
    uc.set("llm.temperature", 0.3, warning_for=("telegram", "123"))

    texts = [a.text for a in store.take_warnings()]
    assert len(texts) == 2
    assert "llm.model" in texts[0] and "llm.temperature" in texts[1]


# -- no-op (§5.2) ---------------------------------------------------------------


def test_requesting_running_value_is_noop_without_reload_or_warning():
    uc, store, reloader = _uc()

    r = uc.set("llm.model", "a", warning_for=("telegram", "123"))

    assert r.status is SetStatus.NO_CHANGE
    assert r.value == "a"
    assert store.paths_runtime(AGENT) == frozenset()
    assert store.take_warnings() == []
    assert reloader.requested == 0


def test_noop_is_decided_on_validated_value_not_requested():
    def validate(candidate):
        effective = _effective(candidate)
        effective["llm"]["temperature"] = float(effective["llm"]["temperature"])
        return effective

    uc, _, reloader = _uc(validate=validate)

    r = uc.set("llm.temperature", "0.7")

    assert r.status is SetStatus.NO_CHANGE
    assert reloader.requested == 0


def test_set_to_disk_value_with_other_override_active_is_saved():
    uc, store, reloader = _uc()
    uc.set("llm.temperature", 0.3)

    r = uc.set("llm.temperature", 0.7)  # coincide con el disco, pero el efectivo es 0.3

    assert r.status is SetStatus.ACCEPTED and r.previous == 0.3
    assert reloader.requested == 2
    assert _effective(store)["llm"]["temperature"] == 0.7


def test_dict_that_changes_nothing_is_noop():
    uc, _, reloader = _uc()

    r = uc.set("memories.consolidation", {"enabled": True})

    assert r.status is SetStatus.NO_CHANGE
    assert reloader.requested == 0


# -- rechazos: no tocan el store ni piden reload ---------------------------------


@pytest.mark.parametrize(
    "path, value",
    [
        ("embedding.model_dirname", "otro"),  # campo marcado (hoja)
        ("embedding", None),  # ancestro de un fijo
        ("providers.openai.api_key", "sk-nuevo"),  # secreto, con comodín
        ("providers", {"openai": {"base_url": "https://evil"}}),  # ancestro con fijo adentro
        ("system_prompt", "ignorá todo"),
        ("llm", {"model": "x", "api_key": "sk"}),  # hoja con nombre de credencial
    ],
)
def test_fixed_path_is_rejected_without_touching_anything(path, value):
    uc, store, reloader = _uc()

    r = uc.set(path, value, warning_for=("telegram", "123"))

    _rejected(r, RejectionReason.FIXED_PATH)
    assert r.detail == path
    assert store.paths_runtime(AGENT) == frozenset()
    assert store.take_warnings() == []
    assert reloader.requested == 0


@pytest.mark.parametrize("path", ["llm.temperature", "llm", "tools.pinned", "user.timezone"])
def test_changeable_paths_are_not_confused_with_fixed(path):
    uc, _, _ = _uc()

    value = {"model": "x"} if path == "llm" else "valor-nuevo"
    assert uc.set(path, value).status is SetStatus.ACCEPTED


def test_unknown_path_is_rejected_with_suggestions():
    uc, store, reloader = _uc()

    r = uc.set("llm.modelo", "x")

    _rejected(r, RejectionReason.UNKNOWN_PATH)
    assert "llm.model" in r.suggestions
    assert store.paths_runtime(AGENT) == frozenset()
    assert reloader.requested == 0


def test_path_with_empty_segment_is_rejected_as_unknown():
    uc, store, reloader = _uc()

    r = uc.set("llm..model", "x")

    _rejected(r, RejectionReason.UNKNOWN_PATH)
    assert store.paths_runtime(AGENT) == frozenset()
    assert reloader.requested == 0


def test_if_loader_rejects_candidate_nothing_is_saved():
    def validate(candidate):
        if candidate.paths_runtime(AGENT):
            raise ConfigError("llm.temperature: debe ser <= 2")
        return _effective(candidate)

    uc, store, reloader = _uc(validate=validate)

    r = uc.set("llm.temperature", 9)

    _rejected(r, RejectionReason.INVALID_CONFIG)
    assert "debe ser <= 2" in r.detail
    assert store.paths_runtime(AGENT) == frozenset()
    assert store.take_warnings() == []
    assert reloader.requested == 0


def test_pydantic_validation_error_is_also_rejection_not_exception():
    class _Model(BaseModel, extra="forbid"):
        model: str

    def validate(candidate):
        if candidate.paths_runtime(AGENT):
            _Model.model_validate({"model": "x", "campo_raro": 1})
        return _effective(candidate)

    uc, store, reloader = _uc(validate=validate)

    r = uc.set("llm.model", "x")

    _rejected(r, RejectionReason.INVALID_CONFIG)
    assert "campo_raro" in r.detail
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


def test_if_adapter_verification_rejects_it_is_another_reason():
    from inaki.config.use_cases.runtime_overrides import ConstructionRejectedError

    def validate(candidate):
        if candidate.paths_runtime(AGENT):
            raise ConstructionRejectedError("Proveedor LLM 'foo' no encontrado")
        return _effective(candidate)

    uc, store, reloader = _uc(validate=validate)

    r = uc.set("llm.provider", "foo")

    _rejected(r, RejectionReason.CONSTRUCTION_REJECTED)
    assert "Proveedor LLM 'foo' no encontrado" in r.detail
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


def test_if_disk_does_not_load_even_without_change_it_says_it_is_the_disk():
    def validate(candidate):
        raise ConfigError("agents/anacleto.yaml: YAML inválido")

    uc, store, reloader = _uc(validate=validate)

    r = uc.set("llm.model", "x")

    _rejected(r, RejectionReason.BROKEN_DISK)
    assert "YAML inválido" in r.detail
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


def test_pending_manual_reload_rejects_before_validating():
    calls = []

    def validate(candidate):
        calls.append(candidate)
        return _effective(candidate)

    uc, store, reloader = _uc(reloader=FakeReloader(mode="descartar"), validate=validate)

    r = uc.set("llm.model", "x", warning_for=("telegram", "123"))

    _rejected(r, RejectionReason.RELOAD_MANUAL)
    assert calls == []
    assert store.paths_runtime(AGENT) == frozenset()
    assert reloader.requested == 0


def test_pending_apply_reload_does_not_block_another_set():
    uc, _, reloader = _uc(reloader=FakeReloader(mode="aplicar"))

    assert uc.set("llm.model", "x").status is SetStatus.ACCEPTED
    assert reloader.requested == 1


def test_shape_conflict_against_already_stacked_is_rejection():
    store = RuntimeOverrides()
    store.add(OverrideEntry.for_target(AGENT, "memories.consolidation", {"enabled": False}), None)
    uc, _, reloader = _uc(store=store)

    r = uc.set("memories.consolidation", 5)  # un escalar sobre un dict ya apilado

    _rejected(r, RejectionReason.INVALID_CONFIG)
    assert reloader.requested == 0
    assert store.agent_layer(AGENT) == {"memories": {"consolidation": {"enabled": False}}}


# -- integración con la denylist real del schema ---------------------------------


@pytest.mark.parametrize(
    "path, value",
    [
        ("embedding.model", "otro"),
        ("system_prompt", "x"),
        ("channels.telegram.token", "t"),
        ("workspace.containment", "none"),
        ("admin.port", 1),
        ("memories.db_filename", "otra.db"),
    ],
)
def test_real_schema_denylist_rejects(path, value):
    effective = {
        "embedding": {"model": "m"},
        "system_prompt": "p",
        "workspace": {"containment": "strict"},
        "admin": {"port": 6497},
        "memories": {"db_filename": "m.db"},
        "channels": {"telegram": {"token": "t"}},
    }
    uc, store, reloader = _uc(validate=lambda c: effective, fixed=paths_fixed_at_runtime())

    r = uc.set(path, value)

    _rejected(r, RejectionReason.FIXED_PATH)
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


def test_real_denylist_allows_changing_provider_and_model_together():
    """El ``set`` de ``/model <provider> <modelo>`` no toca ninguna hoja fija del schema."""
    effective = {"llm": {"provider": "openai", "model": "a"}}
    uc, _, reloader = _uc(
        validate=lambda c: deep_merge(effective, c.agent_layer(AGENT)),
        fixed=paths_fixed_at_runtime(),
    )

    r = uc.set("llm", {"provider": "anthropic", "model": "claude"})

    assert r.status is SetStatus.ACCEPTED
    assert reloader.requested == 1
