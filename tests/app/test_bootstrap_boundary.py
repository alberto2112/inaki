"""``assemble`` va dentro de ``config_boundary``, en el arranque y en cada reload.

El loader no sabe todo: un ``llm.provider`` que no existe o una credencial que
falta los descubre la factory al ensamblar. Ese ``ConfigError`` tiene que salir
como el del loader — mensaje limpio y ``EXIT_CONFIG`` —, no como un traceback (y, en el
reload, no como un exit 0 que systemd no reinicia).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from inaki.app import bootstrap as bootstrap_mod
from inaki.config.boundary import EXIT_CONFIG, EXIT_RESTART
from inaki.shared.errors import ConfigError


def test_startup_with_assembly_rejected_exits_clean_with_exit_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _broken_assemble(*_a, **_k):
        raise ConfigError("Proveedor LLM 'nope' no encontrado. Disponibles: ['groq']")

    monkeypatch.setattr("inaki.app.assembly.assemble", _broken_assemble)

    with pytest.raises(SystemExit) as output:
        bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    assert output.value.code == EXIT_CONFIG
    err = capsys.readouterr().err
    assert "Error de configuración" in err
    assert "Proveedor LLM 'nope'" in err
    assert "Traceback" not in err


def test_reload_with_assembly_rejected_exits_clean_and_requests_restart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = {"n": 0}

    def _assemble(*_a, **_k):
        # El primero (arranque) anda; el del reload, con la config ya editada, no.
        calls["n"] += 1
        if calls["n"] == 1:
            return MagicMock(name="inicial")
        raise ConfigError("Provider 'groq' requiere credenciales pero no tiene api_key.")

    monkeypatch.setattr("inaki.app.assembly.assemble", _assemble)
    monkeypatch.setattr(bootstrap_mod, "bootstrap", lambda *_a, **_k: (MagicMock(), MagicMock()))

    async def _run_daemon_that_reloads(bootstrap_fn, initial, **_k):
        bootstrap_fn()

    monkeypatch.setattr("inaki.app.runner.run_daemon", _run_daemon_that_reloads)

    with pytest.raises(SystemExit) as output:
        bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    # Un reload NO usa EXIT_CONFIG: reiniciar desde disco puede arreglarlo.
    assert output.value.code == EXIT_RESTART
    err = capsys.readouterr().err
    assert "requiere credenciales" in err
    assert "Traceback" not in err


def test_single_store_travels_startup_and_to_each_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """El store es estado del PROCESO: nace en ``run_daemon_mode`` y sobrevive al loop.

    El arranque y el re-bootstrap tienen que ver el MISMO objeto, si no un ``config_set``
    aceptado antes del reload se perdería sin que nadie lo descarte.
    """
    seen: dict = {"ensamblar": [], "bootstrap": []}

    def _assemble(*_a, overrides=None, **_k):
        seen["ensamblar"].append(overrides)
        return MagicMock(name="runtime")

    def _bootstrap(*_a, overrides=None, **_k):
        seen["bootstrap"].append(overrides)
        return MagicMock(), MagicMock()

    monkeypatch.setattr("inaki.app.assembly.assemble", _assemble)
    monkeypatch.setattr(bootstrap_mod, "bootstrap", _bootstrap)

    async def _run_daemon_that_reloads(bootstrap_fn, initial, **kwargs):
        seen["al_arrancar"] = kwargs.get("on_startup")
        bootstrap_fn()
        bootstrap_fn()

    monkeypatch.setattr("inaki.app.runner.run_daemon", _run_daemon_that_reloads)

    bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    (initial, primer_reload, second_reload) = seen["ensamblar"]
    assert initial is not None
    assert primer_reload is initial and second_reload is initial
    assert seen["bootstrap"] == [initial, initial]
    # El runner recibe el hook de avisos: sin él, el cambio aplicado quedaría mudo.
    assert callable(seen["al_arrancar"])


def test_backup_jobs_live_for_the_process_and_stop_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One ``BackupJobs`` for the whole process: started before the first assembly, handed
    to it and to every reload (an export survives ``/reload``), and shut down even when
    the runner exits with an error."""
    events: list[object] = []
    jobs = MagicMock(name="jobs")

    def _start() -> list[object]:
        events.append("start")
        return []

    jobs.start.side_effect = _start
    jobs.shutdown.side_effect = lambda timeout: events.append(("shutdown", timeout))
    monkeypatch.setattr("inaki.backup.wiring.build_backup_jobs", lambda home: jobs)

    def _assemble(*_a, backup_jobs=None, **_k):
        events.append(backup_jobs)
        return MagicMock(name="runtime")

    monkeypatch.setattr("inaki.app.assembly.assemble", _assemble)
    monkeypatch.setattr(bootstrap_mod, "bootstrap", lambda *_a, **_k: (MagicMock(), MagicMock()))

    async def _run_daemon_that_reloads_then_dies(bootstrap_fn, initial, **kwargs):
        bootstrap_fn()
        raise SystemExit(1)

    monkeypatch.setattr("inaki.app.runner.run_daemon", _run_daemon_that_reloads_then_dies)

    with pytest.raises(SystemExit):
        bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    assert events == ["start", jobs, jobs, ("shutdown", 10.0)]


def test_reload_with_overrides_whose_assembly_fails_requests_restart_without_retry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sin rollback (D6): el ensamblado falla UNA vez y el proceso sale; no hay segundo
    intento "sin los overrides" en el mismo proceso (systemd reinicia desde disco)."""
    calls = {"n": 0}

    def _assemble(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return MagicMock(name="inicial")
        raise ConfigError("fuente de knowledge ilegible")

    monkeypatch.setattr("inaki.app.assembly.assemble", _assemble)
    monkeypatch.setattr(bootstrap_mod, "bootstrap", lambda *_a, **_k: (MagicMock(), MagicMock()))

    async def _run_daemon_that_reloads(bootstrap_fn, initial, **_k):
        bootstrap_fn()

    monkeypatch.setattr("inaki.app.runner.run_daemon", _run_daemon_that_reloads)

    with pytest.raises(SystemExit) as output:
        bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    assert output.value.code == EXIT_RESTART
    assert calls["n"] == 2
    assert "fuente de knowledge ilegible" in capsys.readouterr().err


def test_re_bootstrap_reload_requests_restart_also_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """La carga del reload (``bootstrap``) va con el mismo código que su ensamblado: un
    YAML roto en disco lo detecta el arranque limpio siguiente, que sale con
    ``EXIT_CONFIG`` y ahí se para."""
    seen: list[int] = []

    def _bootstrap(*_a, exit_code: int = EXIT_CONFIG, **_k):
        seen.append(exit_code)
        return MagicMock(), MagicMock()

    monkeypatch.setattr(bootstrap_mod, "bootstrap", _bootstrap)
    monkeypatch.setattr("inaki.app.assembly.assemble", lambda *_a, **_k: MagicMock())

    async def _run_daemon_that_reloads(bootstrap_fn, initial, **_k):
        bootstrap_fn()

    monkeypatch.setattr("inaki.app.runner.run_daemon", _run_daemon_that_reloads)

    bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    assert seen == [EXIT_RESTART]
