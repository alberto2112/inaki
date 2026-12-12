"""``DaemonReloader`` con modos: el reload manual descarta, el de ``config_set`` aplica.

El ``/reload`` manual (las tres puertas: REST, CLI, Telegram) descarta los overrides
de runtime en el momento del pedido y devuelve qué descartó. El reload que dispara
``config_set`` (``request_reload_to_apply``) los conserva: el bootstrap los lee
del store. Si ambos coinciden, gana el manual.
"""

from __future__ import annotations

from inaki.app.reloader import DaemonReloader
from inaki.config.ports import IReloadRequester
from inaki.config.runtime_overrides import PendingWarning, OverrideEntry, RuntimeOverrides


def _store_with_changes() -> RuntimeOverrides:
    store = RuntimeOverrides()
    store.add(
        OverrideEntry.for_target("anacleto", "llm.model", "gpt-5-mini"),
        PendingWarning("anacleto", "telegram", "123", "Volví"),
    )
    store.add(OverrideEntry.for_target("anacleto", "llm.temperature", 0.3), None)
    return store


def test_state_initial_without_request():
    reloader = DaemonReloader()

    assert reloader.was_triggered() is False
    assert reloader.mode is None


def test_request_reload_without_store_returns_list_empty_and_fires():
    reloader = DaemonReloader()

    assert reloader.request_reload() == []
    assert reloader.was_triggered() is True
    assert reloader.mode == "descartar"


def test_request_reload_manual_discards_and_returns_lines():
    store = _store_with_changes()
    reloader = DaemonReloader(store)

    discarded = reloader.request_reload()

    assert discarded == [
        "anacleto: llm.model = 'gpt-5-mini'",
        "anacleto: llm.temperature = 0.3",
    ]
    # El store quedó vacío: ni capas ni avisos sobreviven al reload manual.
    assert store.layers_per_agent() == {}
    assert store.take_warnings() == []
    assert reloader.mode == "descartar"
    assert reloader.was_triggered() is True


def test_request_reload_pending_apply_keeps_store():
    store = _store_with_changes()
    reloader = DaemonReloader(store)

    reloader.request_reload_to_apply()

    assert reloader.was_triggered() is True
    assert reloader.mode == "aplicar"
    assert store.agent_layer("anacleto") == {"llm": {"model": "gpt-5-mini", "temperature": 0.3}}
    assert len(store.take_warnings()) == 1


def test_pending_apply_is_idempotent():
    reloader = DaemonReloader(_store_with_changes())

    reloader.request_reload_to_apply()
    reloader.request_reload_to_apply()

    assert reloader.mode == "aplicar"


def test_manual_wins_over_pending_apply_previous():
    store = _store_with_changes()
    reloader = DaemonReloader(store)
    reloader.request_reload_to_apply()

    discarded = reloader.request_reload()

    assert reloader.mode == "descartar"
    assert len(discarded) == 2
    assert store.layers_per_agent() == {}


def test_pending_apply_does_not_overwrite_manual_previous():
    store = _store_with_changes()
    reloader = DaemonReloader(store)
    reloader.request_reload()

    reloader.request_reload_to_apply()

    assert reloader.mode == "descartar"


async def test_wait_for_reload_released_by_either():
    for fire in ("request_reload", "request_reload_to_apply"):
        reloader = DaemonReloader(RuntimeOverrides())
        getattr(reloader, fire)()
        await reloader.wait_for_reload()  # no cuelga
        assert reloader.was_triggered() is True


def test_meets_protocol_that_consumes_config():
    """El use case de config lee ``modo`` / ``was_triggered`` / ``request_reload_to_apply``
    por un Protocol propio: ``config`` no importa ``app``."""
    assert isinstance(DaemonReloader(), IReloadRequester)
