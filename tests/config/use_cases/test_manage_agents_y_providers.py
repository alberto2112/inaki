"""``ManageAgentsUseCase`` y ``ManageProvidersUseCase``: validados, con rollback y con guards."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from inaki.config.adapters.yaml_repository import YamlRepository
from inaki.config.use_cases.apply_changes import InvalidConfigError
from inaki.config.use_cases.manage_agents import EntityInUseError, ManageAgentsUseCase
from inaki.config.use_cases.manage_providers import ManageProvidersUseCase
from inaki.config.ports import LayerName
from inaki.shared.errors import AgentNotFoundError, AgentAlreadyExistsError
from tests.agents_on_disk import write_agent


@pytest.fixture
def repo(tmp_path: Path) -> YamlRepository:
    (tmp_path / "config").mkdir()
    (tmp_path / "agents").mkdir()
    (tmp_path / "config" / "global.yaml").write_text(
        "app:\n  default_agent: dev\n"
        "providers:\n  openrouter:\n    api_key: sk\n  groq:\n    api_key: gk\n"
        "llm:\n  provider: openrouter\n"
    )
    write_agent(tmp_path / "agents", "dev", "id: dev\nname: Dev\n")
    write_agent(
        tmp_path / "agents", "otro", "id: otro\nname: Otro\ntranscription:\n  provider: groq\n"
    )
    return YamlRepository(config_dir=tmp_path / "config", agents_dir=tmp_path / "agents")


def _rejects(msg: str) -> MagicMock:
    return MagicMock(side_effect=ValueError(msg))


# --- agentes -----------------------------------------------------------------


def test_create_writes_template_and_sub_agent_goes_to_its_directory(
    tmp_path: Path, repo: YamlRepository
) -> None:
    uc = ManageAgentsUseCase(repo, validate=MagicMock())
    uc.create("nuevo", "Nuevo", description="d", system_prompt="Sos Nuevo.")
    uc.create("worker", "Worker", sub_agent=True)

    a = dict(repo.read_layer(LayerName.AGENT, agent_id="nuevo"))
    assert a == {"id": "nuevo", "name": "Nuevo", "description": "d", "system_prompt": "Sos Nuevo."}
    assert (tmp_path / "agents" / "sub" / "worker" / "SOUL.md").exists()
    assert repo.list_agents() == ["dev", "nuevo", "otro"] and repo.list_sub_agents() == ["worker"]


def test_create_rejected_by_loader_leaves_no_file(tmp_path: Path, repo: YamlRepository) -> None:
    uc = ManageAgentsUseCase(repo, validate=_rejects("token de Telegram duplicado"))
    with pytest.raises(InvalidConfigError, match="duplicado"):
        uc.create("nuevo", "Nuevo")
    assert not (tmp_path / "agents" / "main" / "nuevo").exists()


def test_create_with_taken_id_touches_nothing(tmp_path: Path, repo: YamlRepository) -> None:
    validate = MagicMock()
    with pytest.raises(AgentAlreadyExistsError):
        ManageAgentsUseCase(repo, validate).create("dev", "Otro Dev")
    validate.assert_not_called()
    assert repo.read_layer(LayerName.AGENT, agent_id="dev")["name"] == "Dev"


def test_delete_restores_yaml_if_loader_rejects(tmp_path: Path, repo: YamlRepository) -> None:
    uc = ManageAgentsUseCase(repo, validate=_rejects("algo dependía de 'otro'"))
    with pytest.raises(InvalidConfigError):
        uc.delete("otro")
    assert repo.read_layer(LayerName.AGENT, agent_id="otro")["name"] == "Otro"


def test_default_agent_or_nonexistent_one_is_not_deleted(repo: YamlRepository) -> None:
    uc = ManageAgentsUseCase(repo, validate=MagicMock())
    with pytest.raises(EntityInUseError, match="default_agent"):
        uc.delete("dev")
    with pytest.raises(AgentNotFoundError):
        uc.delete("fantasma")
    uc.delete("otro")
    assert repo.list_agents() == ["dev"]


# --- providers ---------------------------------------------------------------


def test_save_creates_or_edits_without_overwriting_api_key_if_empty(
    tmp_path: Path, repo: YamlRepository
) -> None:
    uc = ManageProvidersUseCase(repo, validate=MagicMock())
    uc.save("ollama", base_url="http://pi:11434")
    uc.save("openrouter", api_key="", type="openrouter")

    g = yaml.safe_load((tmp_path / "config" / "global.yaml").read_text())
    assert g["providers"]["ollama"] == {"base_url": "http://pi:11434"}
    assert g["providers"]["openrouter"] == {"api_key": "sk", "type": "openrouter"}
    assert [p.key for p in uc.list_items()] == ["groq", "ollama", "openrouter"]
    assert not any(hasattr(p, "api_key") for p in uc.list_items()), (
        "listar nunca expone la credencial"
    )


def test_save_rejected_by_loader_restores_global(tmp_path: Path, repo: YamlRepository) -> None:
    before = (tmp_path / "config" / "global.yaml").read_text()
    uc = ManageProvidersUseCase(repo, validate=_rejects("providers.x: type desconocido"))
    with pytest.raises(InvalidConfigError):
        uc.save("x", type="no-existe")
    assert yaml.safe_load((tmp_path / "config" / "global.yaml").read_text()) == yaml.safe_load(
        before
    )


def test_referenced_provider_in_global_or_agent_is_not_deleted(
    repo: YamlRepository,
) -> None:
    uc = ManageProvidersUseCase(repo, validate=MagicMock())
    with pytest.raises(EntityInUseError, match="global:llm.provider"):
        uc.delete("openrouter")
    with pytest.raises(EntityInUseError, match="otro:transcription.provider"):
        uc.delete("groq")
    assert uc.references("groq") == [("otro", "transcription.provider")]


def test_deleting_free_provider_takes_credential_with_it(
    tmp_path: Path, repo: YamlRepository
) -> None:
    uc = ManageProvidersUseCase(repo, validate=MagicMock())
    uc.save("libre", api_key="secreto-libre-123")
    assert "secreto-libre-123" in (tmp_path / "config" / "global.yaml").read_text()
    uc.delete("libre")
    g = yaml.safe_load((tmp_path / "config" / "global.yaml").read_text())
    assert "libre" not in g["providers"]
    assert "secreto-libre-123" not in (tmp_path / "config" / "global.yaml").read_text()


def test_agent_with_own_ext_is_not_deleted(tmp_path: Path, repo: YamlRepository) -> None:
    ext = tmp_path / "agents" / "main" / "otro" / "ext"
    ext.mkdir()
    (ext / "tool.py").write_text("x = 1\n")

    with pytest.raises(EntityInUseError, match="ext"):
        ManageAgentsUseCase(repo, validate=MagicMock()).delete("otro")

    assert (ext / "tool.py").exists()
    assert repo.read_layer(LayerName.AGENT, agent_id="otro")["name"] == "Otro"
