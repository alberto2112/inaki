"""``inaki init``: escribe por los use cases de config, valida con el loader y es idempotente."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from inaki.cli import app
from inaki.config.home import set_inaki_home
from inaki.identity.domain.usuario import Usuario
from tests.agentes_en_disco import leer_agente


@pytest.fixture
def home(tmp_path: Path):
    """El callback raíz fija el home con ``--home`` y lo propaga a env: limpiar las dos cosas."""
    h = tmp_path / "inaki-home"
    yield h
    set_inaki_home(None)
    os.environ.pop("INAKI_HOME", None)


def _init(home: Path, entrada: str, *extra: str):
    return CliRunner().invoke(
        app, ["--home", str(home), "init", "--no-model", *extra], input=entrada
    )


# Provider (default) / API key / Base URL / Modelo (default) / Id / Nombre / Descripción /
# System prompt / ¿Telegram? / Token / ¿Crear tu usuario operador?
_PRIMERA_VEZ = "\nsk-test\n\n\n\nInaki\nAsistente\nSos Inaki.\ny\n123:ABC\nn\n"


def test_primera_vez_escribe_provider_agente_y_telegram_y_valida(home: Path) -> None:
    result = _init(home, _PRIMERA_VEZ)

    assert result.exit_code == 0, result.output
    assert "Configuración válida" in result.output

    global_yaml = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert global_yaml["providers"]["openrouter"]["api_key"] == "sk-test"
    assert "base_url" not in global_yaml["providers"]["openrouter"]
    assert global_yaml["llm"]["provider"] == "openrouter"
    assert global_yaml["app"]["default_agent"] == "general"

    agente = leer_agente(home / "agents", "general")
    assert agente["name"] == "Inaki" and agente["system_prompt"] == "Sos Inaki."
    assert agente["channels"]["telegram"] == {"token": "123:ABC"}
    assert oct((home / "config" / "global.yaml").stat().st_mode & 0o777) == "0o600"


def test_segunda_vez_no_pisa_la_credencial_ni_crea_otro_agente(home: Path) -> None:
    assert _init(home, _PRIMERA_VEZ).exit_code == 0

    # Provider (default) / ¿Reemplazar api_key? n / Base URL / Modelo / ¿Crear otro agente? n
    result = _init(home, "\nn\n\n\nn\n")

    assert result.exit_code == 0, result.output
    assert "se conserva la credencial existente" in result.output
    global_yaml = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert global_yaml["providers"]["openrouter"]["api_key"] == "sk-test"
    assert global_yaml["app"]["default_agent"] == "general"
    assert sorted(p.name for p in (home / "agents" / "main").iterdir()) == ["general"]


def test_provider_desconocido_aborta_antes_de_escribir(home: Path) -> None:
    result = _init(home, "no-existe\n")

    assert result.exit_code == 1
    assert "no es un adapter conocido" in result.output
    assert not list((home / "agents" / "main").iterdir())
    assert "providers" not in yaml.safe_load((home / "config" / "global.yaml").read_text())


def test_la_descarga_del_modelo_va_al_model_dirname_anclado_al_home(home: Path) -> None:
    with patch("inaki.embedding.download.descargar_modelo_e5") as descargar:
        result = CliRunner().invoke(app, ["--home", str(home), "init"], input=_PRIMERA_VEZ + "y\n")

    assert result.exit_code == 0, result.output
    descargar.assert_called_once()
    assert descargar.call_args.args[0] == home / "models" / "e5-small"
    assert "modelo listo" in result.output


def test_telegram_solo_escribe_el_token(home: Path) -> None:
    """Quién habla y quién opera ya no se declara en el YAML: lo decide ``inaki users``."""
    result = _init(home, _PRIMERA_VEZ)

    assert result.exit_code == 0, result.output
    telegram = leer_agente(home / "agents", "general")["channels"]["telegram"]
    assert telegram == {"token": "123:ABC"}


def test_no_escribe_listas_de_ids(home: Path) -> None:
    """El YAML del agente no lleva ``allowed_user_ids`` ni ``operator_user_ids``."""
    result = _init(home, _PRIMERA_VEZ)

    assert result.exit_code == 0, result.output
    assert "allowed_user_ids" not in result.output and "operator_user_ids" not in result.output
    texto = (home / "agents" / "main" / "general" / "config.yaml").read_text()
    assert "allowed_user_ids" not in texto and "operator_user_ids" not in texto


def _usuarios(home: Path) -> Sequence[Usuario]:
    import asyncio

    from inaki.config import load_global_config
    from inaki.identity.wiring import build_identity_cli

    global_cfg, _ = load_global_config(home / "config")
    return asyncio.run(build_identity_cli(global_cfg.identity).list())


def test_ofrece_crear_operador_y_muestra_token(home: Path) -> None:
    # ... Token / ¿Crear tu usuario operador? y / Id
    entrada = _PRIMERA_VEZ[: -len("n\n")] + "y\nalberto\n"

    result = _init(home, entrada)

    assert result.exit_code == 0, result.output
    assert "¿Crear tu usuario operador?" in result.output
    usuarios = _usuarios(home)
    assert [(u.id, u.rol.value) for u in usuarios] == [("alberto", "operator")]
    assert "Token de registro:" in result.output
    assert "/start" in result.output and "privado" in result.output


def test_rechazar_oferta_no_crea_usuario(home: Path) -> None:
    result = _init(home, _PRIMERA_VEZ)

    assert result.exit_code == 0, result.output
    assert "¿Crear tu usuario operador?" in result.output
    assert "Token de registro" not in result.output
    assert _usuarios(home) == []


def test_operador_ya_existente_no_corta_el_asistente(home: Path) -> None:
    """Si el id ya existe (p. ej. un segundo agente), init avisa y sigue: no sale con 1
    ni se saltea los pasos que vienen después (la descarga del modelo)."""
    alta = CliRunner().invoke(app, ["--home", str(home), "users", "add", "alberto", "--operator"])
    assert alta.exit_code == 0, alta.output
    entrada = _PRIMERA_VEZ[: -len("n\n")] + "y\nalberto\n"

    with patch("inaki.embedding.download.descargar_modelo_e5"):
        result = CliRunner().invoke(app, ["--home", str(home), "init"], input=entrada + "y\n")

    assert result.exit_code == 0, result.output
    assert "Ya existe el usuario 'alberto'" in result.output
    assert "inaki users token alberto" in result.output
    assert "Token de registro" not in result.output
    assert "modelo listo" in result.output
    assert [u.id for u in _usuarios(home)] == ["alberto"]
