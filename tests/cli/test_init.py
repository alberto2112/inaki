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
from inaki.identity.domain.user import User
from tests.agents_on_disk import read_agent


@pytest.fixture
def home(tmp_path: Path):
    """El callback raíz fija el home con ``--home`` y lo propaga a env: limpiar las dos cosas."""
    h = tmp_path / "inaki-home"
    yield h
    set_inaki_home(None)
    os.environ.pop("INAKI_HOME", None)


def _init(home: Path, entry: str, *extra: str):
    return CliRunner().invoke(app, ["--home", str(home), "init", "--no-model", *extra], input=entry)


# Provider (default) / API key / Base URL / Modelo (default) / Id / Nombre / Descripción /
# System prompt / ¿Telegram? / Token / ¿Crear tu usuario operador?
_FIRST_TIME = "\nsk-test\n\n\n\nInaki\nAsistente\nSos Inaki.\ny\n123:ABC\nn\n"


def test_first_time_writes_provider_agent_and_telegram_and_validates(home: Path) -> None:
    result = _init(home, _FIRST_TIME)

    assert result.exit_code == 0, result.output
    assert "Configuración válida" in result.output

    global_yaml = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert global_yaml["providers"]["openrouter"]["api_key"] == "sk-test"
    assert "base_url" not in global_yaml["providers"]["openrouter"]
    assert global_yaml["llm"]["provider"] == "openrouter"
    assert global_yaml["app"]["default_agent"] == "general"

    agent = read_agent(home / "agents", "general")
    assert agent["name"] == "Inaki" and agent["system_prompt"] == "Sos Inaki."
    assert agent["channels"]["telegram"] == {"enabled": True, "token": "123:ABC"}
    assert oct((home / "config" / "global.yaml").stat().st_mode & 0o777) == "0o600"


def test_second_time_does_not_overwrite_credential_or_create_other_agent(home: Path) -> None:
    assert _init(home, _FIRST_TIME).exit_code == 0

    # Provider (default) / ¿Reemplazar api_key? n / Base URL / Modelo / ¿Crear otro agente? n
    result = _init(home, "\nn\n\n\nn\n")

    assert result.exit_code == 0, result.output
    assert "se conserva la credencial existente" in result.output
    global_yaml = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert global_yaml["providers"]["openrouter"]["api_key"] == "sk-test"
    assert global_yaml["app"]["default_agent"] == "general"
    assert sorted(p.name for p in (home / "agents" / "main").iterdir()) == ["general"]


def test_unknown_provider_aborts_before_writing(home: Path) -> None:
    result = _init(home, "no-existe\n")

    assert result.exit_code == 1
    assert "no es un adapter conocido" in result.output
    assert not list((home / "agents" / "main").iterdir())
    assert "providers" not in yaml.safe_load((home / "config" / "global.yaml").read_text())


def test_model_download_goes_to_home_anchored_model_dirname(home: Path) -> None:
    with patch("inaki.embedding.download.download_e5_model") as download:
        result = CliRunner().invoke(app, ["--home", str(home), "init"], input=_FIRST_TIME + "y\n")

    assert result.exit_code == 0, result.output
    download.assert_called_once()
    assert download.call_args.args[0] == home / "models" / "e5-small"
    assert "modelo listo" in result.output


def test_telegram_only_writes_token(home: Path) -> None:
    """Quién habla y quién opera ya no se declara en el YAML: lo decide ``inaki users``."""
    result = _init(home, _FIRST_TIME)

    assert result.exit_code == 0, result.output
    telegram = read_agent(home / "agents", "general")["channels"]["telegram"]
    assert telegram == {"enabled": True, "token": "123:ABC"}


def test_does_not_write_id_lists(home: Path) -> None:
    """El YAML del agente no lleva ``allowed_user_ids`` ni ``operator_user_ids``."""
    result = _init(home, _FIRST_TIME)

    assert result.exit_code == 0, result.output
    assert "allowed_user_ids" not in result.output and "operator_user_ids" not in result.output
    text = (home / "agents" / "main" / "general" / "config.yaml").read_text()
    assert "allowed_user_ids" not in text and "operator_user_ids" not in text


def _users(home: Path) -> Sequence[User]:
    import asyncio

    from inaki.config import load_global_config
    from inaki.identity.wiring import build_identity_cli

    global_cfg, _ = load_global_config(home / "config")
    return asyncio.run(build_identity_cli(global_cfg.identity).list())


def test_offers_to_create_operator_and_shows_token(home: Path) -> None:
    # ... Token / ¿Crear tu usuario operador? y / Id
    entry = _FIRST_TIME[: -len("n\n")] + "y\nalberto\n"

    result = _init(home, entry)

    assert result.exit_code == 0, result.output
    assert "¿Crear tu usuario operador?" in result.output
    users = _users(home)
    assert [(u.id, u.role.value) for u in users] == [("alberto", "operator")]
    assert "Token de registro:" in result.output
    assert "/start" in result.output and "privado" in result.output


def test_declining_offer_does_not_create_user(home: Path) -> None:
    result = _init(home, _FIRST_TIME)

    assert result.exit_code == 0, result.output
    assert "¿Crear tu usuario operador?" in result.output
    assert "Token de registro" not in result.output
    assert _users(home) == []


def test_existing_operator_does_not_stop_wizard(home: Path) -> None:
    """Si el id ya existe (p. ej. un segundo agente), init avisa y sigue: no sale con 1
    ni se saltea los pasos que vienen después (la descarga del modelo)."""
    created = CliRunner().invoke(
        app, ["--home", str(home), "users", "add", "alberto", "--operator"]
    )
    assert created.exit_code == 0, created.output
    entry = _FIRST_TIME[: -len("n\n")] + "y\nalberto\n"

    with patch("inaki.embedding.download.download_e5_model"):
        result = CliRunner().invoke(app, ["--home", str(home), "init"], input=entry + "y\n")

    assert result.exit_code == 0, result.output
    assert "Ya existe el usuario 'alberto'" in result.output
    assert "inaki users token alberto" in result.output
    assert "Token de registro" not in result.output
    assert "modelo listo" in result.output
    assert [u.id for u in _users(home)] == ["alberto"]
