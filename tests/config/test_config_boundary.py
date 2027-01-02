"""Guard del borde de config: una config rota se LEE, no se descifra.

``config-falla-ruidoso`` prometió que una config que no carga nombra el fichero,
el bloque y la clave a corregir. El dominio cumplía; el borde no. ``_bootstrap``
envolvía en ``try`` la carga del global y **nada más**, así que todo lo que valida
el YAML de un agente salía como traceback de Python con el mensaje bueno enterrado
treinta frames más abajo — y ``inaki config show``, la única herramienta de
diagnóstico del operador, ni siquiera validaba: devolvía **exit 0** listando como
campo válido justo aquello por lo que el daemon se negaba a arrancar.

Estos tests fijan las dos mitades de la regla:

1. Lo que es config del operador sale como UNA línea legible y ``EXIT_CONFIG`` (78).
2. Lo que es un bug NUESTRO sigue saliendo como traceback — ahí el traceback es
   la información, y disfrazarlo de "revisá tu YAML" manda a buscar un typo que
   no existe.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml
from pydantic import BaseModel
from ruamel.yaml import YAMLError as RuamelYAMLError
from typer.testing import CliRunner

from inaki.config.boundary import EXIT_CONFIG, config_boundary
from inaki.config.home import set_inaki_home
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Aísla el home de la instancia: sin esto los tests leerían el ``~/.inaki`` real.

    Se quita ``INAKI_HOME``: el callback raíz del CLI lo lee y pisaría el override, y
    las migraciones de ``ensure_user_config`` reescribirían ese home."""
    monkeypatch.delenv("INAKI_HOME", raising=False)
    set_inaki_home(tmp_path)
    yield tmp_path
    set_inaki_home(None)


def _output(result: Any) -> str:
    """Todo lo que el comando escribió. Click separa stderr según versión."""
    parts = [result.output or ""]
    try:
        parts.append(result.stderr or "")
    except (ValueError, AttributeError):
        pass
    return "".join(parts)


# ---------------------------------------------------------------------------
# El borde atrapa lo que es config del operador
# ---------------------------------------------------------------------------


def _strict_model() -> type[BaseModel]:
    class Strict(BaseModel, extra="forbid"):
        field: int

    return Strict


@pytest.mark.parametrize(
    "exception",
    [
        ConfigError("agents/dev.yaml: 'schedulr' no existe"),
        yaml.YAMLError("indentación rota"),
        RuamelYAMLError("clave duplicada"),
        PermissionError(13, "Permission denied"),
    ],
    ids=["config_error", "yaml_pyyaml", "yaml_ruamel", "permisos"],
)
def test_operator_config_errors_exit_cleanly(
    exception: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        with config_boundary():
            raise exception

    assert exc.value.code == EXIT_CONFIG
    err = capsys.readouterr().err
    assert err.startswith("Error de configuración")
    assert "Traceback" not in err


def test_config_exit_is_ex_config_from_sysexits() -> None:
    """78 = ``EX_CONFIG`` (sysexits.h). La unidad systemd lo lista en
    ``RestartPreventExitStatus``: cambiarlo sin regenerar la unidad devuelve el loop
    de reinicios."""
    assert EXIT_CONFIG == 78


def test_value_rejected_by_schema_also_exits_cleanly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``ValidationError`` no es ``ConfigError``, pero es igual de culpa del YAML."""
    with pytest.raises(SystemExit):
        with config_boundary():
            _strict_model()(campo="no-es-un-int")  # type: ignore[arg-type]

    assert "Error de configuración" in capsys.readouterr().err


def test_our_own_bug_still_exits_as_traceback() -> None:
    """El borde NO es un tragador de excepciones.

    Un `AttributeError` nuestro disfrazado de "revisá tu config" manda al
    operador a buscar un typo que no existe.
    """
    with pytest.raises(AttributeError):
        with config_boundary("/home/pi/.inaki"):
            raise AttributeError("None no tiene 'execute'")


# ---------------------------------------------------------------------------
# El contexto se agrega solo cuando suma
# ---------------------------------------------------------------------------


def test_does_not_repeat_path_the_error_already_carries(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        with config_boundary("/home/pi/.inaki/agents"):
            raise ConfigError("/home/pi/.inaki/agents/dev.yaml: 'schedulr' no existe")

    err = capsys.readouterr().err
    assert err.count("/home/pi/.inaki/agents") == 1, "el path repetido tapa lo que hay que leer"


def test_adds_context_when_error_names_no_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Un shape legacy no dice de qué instancia habla, y con ``--home`` hay varias."""
    with pytest.raises(SystemExit):
        with config_boundary("/srv/inaki-deptB/config"):
            raise ConfigError("Formato legacy detectado en config: 'llm.api_key' ya no existe")

    assert "/srv/inaki-deptB/config" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Los dos comandos que el operador tipea cuando algo no anda
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """``bootstrap`` configura el logging sobre el stderr de ESTE test: no dejarlo colgado."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


_TYPO_AGENT = "name: Dev\ndescription: d\nschedulr:\n  enabled: true\n"
_BROKEN_AGENT = "name: Dev\ndescription: d\ntools:\n  alowed: [read_file]\n"
"""Un typo de un campo con default peligroso: lo que todavía para el arranque."""


def test_startup_goes_on_and_logs_what_it_ignored(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from inaki.app.bootstrap import bootstrap

    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "global.yaml").write_text("delegation: {grant_workdir: true}\n")
    write_agent(home / "agents", "dev", _TYPO_AGENT)

    _, registry = bootstrap(home / "config", home / "agents")

    assert registry.get("dev")
    captured = capsys.readouterr()
    log = captured.out + captured.err
    assert "delegation.grant_workdir" in log and "schedulr" in log


def test_startup_does_not_dump_traceback_with_broken_agent(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """El agujero original: ``AgentRegistry`` quedaba fuera del ``try``."""
    from inaki.app.bootstrap import bootstrap
    from inaki.config import ensure_user_config

    config_dir, agents_dir = home / "config", home / "agents"
    ensure_user_config(config_dir, agents_dir)
    write_agent(agents_dir, "dev", _BROKEN_AGENT)

    with pytest.raises(SystemExit) as exc:
        bootstrap(config_dir, agents_dir)

    assert exc.value.code == EXIT_CONFIG
    err = capsys.readouterr().err
    assert "main/dev" in err
    assert "alowed" in err
    assert "Traceback" not in err


def test_without_agents_startup_exits_as_config_error(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Un ``agents/`` vacío también es config del operador: reiniciar no lo arregla."""
    from inaki.app.bootstrap import bootstrap
    from inaki.config import ensure_user_config

    config_dir, agents_dir = home / "config", home / "agents"
    ensure_user_config(config_dir, agents_dir)

    with pytest.raises(SystemExit) as exc:
        bootstrap(config_dir, agents_dir)

    assert exc.value.code == EXIT_CONFIG
    assert "No hay agentes configurados" in capsys.readouterr().err


def test_config_show_does_not_say_ok_for_config_that_does_not_start(home: Path) -> None:
    """La regresión que más daño hizo.

    ``show`` mergeaba los YAML crudos contra los defaults del schema sin validar:
    con una clave mal escrita en un agente devolvía exit 0 listándolo como campo real,
    mientras el daemon se negaba a levantar por esa misma clave. El operador
    leía el OK de su única herramienta de diagnóstico.
    """
    from inaki.cli import app

    agents_dir = home / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    write_agent(agents_dir, "dev", _BROKEN_AGENT)

    result = CliRunner().invoke(app, ["config", "show"])

    assert result.exit_code == EXIT_CONFIG, "un exit 0 acá es la herramienta mintiendo"
    output = _output(result)
    assert "alowed" in output


def test_config_show_names_what_is_ignored_without_listing_it(home: Path) -> None:
    from inaki.cli import app

    write_agent(home / "agents", "dev", _TYPO_AGENT)

    result = CliRunner().invoke(app, ["config", "show", "--agent", "dev"])

    assert result.exit_code == 0
    assert "schedulr" in _output(result)
    assert "schedulr.enabled" not in _output(result), "no listarlo como si fuera config real"


def test_config_show_still_works_with_healthy_config(home: Path) -> None:
    """La validación no puede volverse un portón cerrado: el camino feliz manda."""
    from inaki.cli import app

    agents_dir = home / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    write_agent(agents_dir, "dev", "name: Dev\ndescription: d\n")

    result = CliRunner().invoke(app, ["config", "show", "--agent", "dev"])

    assert result.exit_code == 0, _output(result)
    assert "llm.provider" in _output(result)
