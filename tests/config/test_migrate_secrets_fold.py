"""Tests de la migración one-shot que pliega los ``*.secrets.yaml`` en su capa principal.

La migración erradica la capa de secrets: `global.secrets.yaml` → `global.yaml`,
`agents/{id}.secrets.yaml` → `agents/{id}.yaml` (ídem sub-agentes). El contenido
del secrets PISA al de la capa principal — mismo orden de precedencia que tenía
el merge eliminado.
"""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from inaki.config.loader import migrate_secrets_into_main_layers

_GLOBAL = """\
# comentario del operador que debe sobrevivir
app:
  default_agent: dev
llm:
  provider: groq
  model: gpt-oss-120b
providers:
  groq:
    base_url: https://api.groq.com/openai/v1
"""

_GLOBAL_SECRETS = """\
providers:
  groq:
    api_key: gsk-secreta
  openai:
    api_key: sk-otra
"""


def _read(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@pytest.fixture
def home(tmp_path: Path) -> tuple[Path, Path]:
    """Devuelve ``(config_dir, agents_dir)`` con el layout real (agents es sibling)."""
    config_dir = tmp_path / "config"
    agents_dir = tmp_path / "agents"
    config_dir.mkdir()
    agents_dir.mkdir()
    return config_dir, agents_dir


def test_folds_global_and_deletes_secrets(home: tuple[Path, Path]) -> None:
    config_dir, agents_dir = home
    (config_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    (config_dir / "global.secrets.yaml").write_text(_GLOBAL_SECRETS, encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    doc = _read(config_dir / "global.yaml")
    # lo que ya estaba sigue estando
    assert doc["app"]["default_agent"] == "dev"
    assert doc["providers"]["groq"]["base_url"] == "https://api.groq.com/openai/v1"
    # y las credenciales se plegaron (merge profundo, no reemplazo del bloque)
    assert doc["providers"]["groq"]["api_key"] == "gsk-secreta"
    assert doc["providers"]["openai"]["api_key"] == "sk-otra"

    assert not (config_dir / "global.secrets.yaml").exists()


def test_preserves_main_layer_comments(home: tuple[Path, Path]) -> None:
    config_dir, agents_dir = home
    (config_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    (config_dir / "global.secrets.yaml").write_text(_GLOBAL_SECRETS, encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    content = (config_dir / "global.yaml").read_text(encoding="utf-8")
    assert "# comentario del operador que debe sobrevivir" in content


def test_secrets_overrides_main_layer(home: tuple[Path, Path]) -> None:
    """Mismo orden de precedencia que el merge que se elimina: secrets gana."""
    config_dir, agents_dir = home
    (config_dir / "global.yaml").write_text("llm:\n  model: viejo\n", encoding="utf-8")
    (config_dir / "global.secrets.yaml").write_text("llm:\n  model: nuevo\n", encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    assert _read(config_dir / "global.yaml")["llm"]["model"] == "nuevo"


def test_main_layer_ends_up_0600(home: tuple[Path, Path]) -> None:
    config_dir, agents_dir = home
    global_yaml = config_dir / "global.yaml"
    global_yaml.write_text(_GLOBAL, encoding="utf-8")
    global_yaml.chmod(0o644)  # permisos laxos previos a la migración
    (config_dir / "global.secrets.yaml").write_text(_GLOBAL_SECRETS, encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    assert stat.S_IMODE(global_yaml.stat().st_mode) == 0o600


def test_folds_agents_and_sub_agents(home: tuple[Path, Path]) -> None:
    config_dir, agents_dir = home
    sub_dir = agents_dir / "sub-agents"
    sub_dir.mkdir()

    (agents_dir / "dev.yaml").write_text("id: dev\nname: Dev\n", encoding="utf-8")
    (agents_dir / "dev.secrets.yaml").write_text(
        "channels:\n  telegram:\n    token: tok-dev\n", encoding="utf-8"
    )
    (sub_dir / "researcher.yaml").write_text("id: researcher\nname: R\n", encoding="utf-8")
    (sub_dir / "researcher.secrets.yaml").write_text(
        "providers:\n  groq:\n    api_key: sk-sub\n", encoding="utf-8"
    )

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    dev = _read(agents_dir / "dev.yaml")
    assert dev["id"] == "dev"
    assert dev["channels"]["telegram"]["token"] == "tok-dev"
    assert not (agents_dir / "dev.secrets.yaml").exists()

    sub = _read(sub_dir / "researcher.yaml")
    assert sub["providers"]["groq"]["api_key"] == "sk-sub"
    assert not (sub_dir / "researcher.secrets.yaml").exists()


def test_idempotent_without_secrets_touches_nothing(home: tuple[Path, Path]) -> None:
    config_dir, agents_dir = home
    global_yaml = config_dir / "global.yaml"
    global_yaml.write_text(_GLOBAL, encoding="utf-8")
    before = global_yaml.read_text(encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)
    migrate_secrets_into_main_layers(config_dir, agents_dir)

    assert global_yaml.read_text(encoding="utf-8") == before


def test_empty_secrets_is_deleted_without_rewriting_main(home: tuple[Path, Path]) -> None:
    """Un secrets con solo comentarios no aporta datos: se borra y la principal queda intacta."""
    config_dir, agents_dir = home
    global_yaml = config_dir / "global.yaml"
    global_yaml.write_text(_GLOBAL, encoding="utf-8")
    before = global_yaml.read_text(encoding="utf-8")
    (config_dir / "global.secrets.yaml").write_text("# solo un header\n", encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    assert not (config_dir / "global.secrets.yaml").exists()
    assert global_yaml.read_text(encoding="utf-8") == before


def test_secrets_without_main_layer_creates_file(home: tuple[Path, Path]) -> None:
    """Un secrets huérfano no se pierde: su contenido funda la capa principal."""
    config_dir, agents_dir = home
    (config_dir / "global.secrets.yaml").write_text(_GLOBAL_SECRETS, encoding="utf-8")

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    doc = _read(config_dir / "global.yaml")
    assert doc["providers"]["groq"]["api_key"] == "gsk-secreta"
    assert not (config_dir / "global.secrets.yaml").exists()


def test_discards_already_migrated_tool_config(home: tuple[Path, Path]) -> None:
    """Si `tool_config.yaml` ya existe, el bloque residual del secrets no ensucia el global."""
    config_dir, agents_dir = home
    (config_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    (config_dir / "tool_config.yaml").write_text("tool_config:\n  exchange:\n    a: 1\n")
    (config_dir / "global.secrets.yaml").write_text(
        "tool_config:\n  exchange:\n    a: 1\nproviders:\n  groq:\n    api_key: gsk\n",
        encoding="utf-8",
    )

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    doc = _read(config_dir / "global.yaml")
    assert "tool_config" not in doc
    assert doc["providers"]["groq"]["api_key"] == "gsk"


def test_unmigrated_tool_config_stays_in_secrets_not_global(
    home: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """Si `tool_config.yaml` no existe, su migración falló al escribir.

    El bloque NO se pliega a `global.yaml` (el store no la lee, y el chequeo
    top-level abortaría el arranque por la clave desconocida): el secrets se
    conserva SOLO con ese bloque, con un WARNING, hasta que el operador
    resuelva. Credenciales de tools no se pierden por un OSError.
    """
    config_dir, agents_dir = home
    (config_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    (config_dir / "global.secrets.yaml").write_text(
        "providers:\n  groq:\n    api_key: gsk\ntool_config:\n  exchange:\n    username: alberto\n",
        encoding="utf-8",
    )

    with caplog.at_level("WARNING"):
        migrate_secrets_into_main_layers(config_dir, agents_dir)

    doc = _read(config_dir / "global.yaml")
    assert "tool_config" not in doc, "plegarlo a global abortaría el arranque"
    assert doc["providers"]["groq"]["api_key"] == "gsk", "el resto SÍ se pliega"
    residual = _read(config_dir / "global.secrets.yaml")
    assert residual == {"tool_config": {"exchange": {"username": "alberto"}}}
    assert "tool_config" in caplog.text


def test_does_not_delete_secrets_if_write_fails(
    home: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regla del repo: escribir lo nuevo ANTES de borrar lo viejo. Si falla, nada se pierde."""
    config_dir, agents_dir = home
    global_yaml = config_dir / "global.yaml"
    global_yaml.write_text(_GLOBAL, encoding="utf-8")
    secrets = config_dir / "global.secrets.yaml"
    secrets.write_text(_GLOBAL_SECRETS, encoding="utf-8")

    open_real = Path.open

    def open_fails(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == global_yaml and args and args[0] == "w":
            raise OSError("disco lleno")
        return open_real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_fails)

    migrate_secrets_into_main_layers(config_dir, agents_dir)

    assert secrets.exists()
    assert _read(secrets)["providers"]["groq"]["api_key"] == "gsk-secreta"


def test_orphan_agent_secrets_does_not_create_an_agent(
    home: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """Un secrets sin su YAML principal es el resto de un agente borrado.

    Plegarlo fundaría un `agents/{id}.yaml` sin `id`, que desde
    `config-falla-ruidoso` aborta el arranque — el agente borrado "resucitaría"
    matando al daemon. Se deja en disco (el loader ya no lo lee) y se avisa.
    """
    config_dir, agents_dir = home
    (agents_dir / "fantasma.secrets.yaml").write_text(
        "channels:\n  telegram:\n    token: tok\n", encoding="utf-8"
    )

    with caplog.at_level("WARNING"):
        migrate_secrets_into_main_layers(config_dir, agents_dir)

    assert not (agents_dir / "fantasma.yaml").exists(), "no debe fundar un agente"
    assert (agents_dir / "fantasma.secrets.yaml").exists(), "las credenciales no se tiran"
    assert "fantasma" in caplog.text
