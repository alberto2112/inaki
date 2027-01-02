"""``ApplyConfigChangesUseCase``: aplica por capa, hereda, y deshace si el validador rechaza."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from inaki.config.adapters.yaml_repository import YamlRepository
from inaki.config.ports import LayerName
from inaki.config.use_cases.apply_changes import ApplyConfigChangesUseCase, InvalidConfigError
from tests.agents_on_disk import write_agent


@pytest.fixture
def repo(tmp_path: Path) -> YamlRepository:
    (tmp_path / "config").mkdir()
    (tmp_path / "agents").mkdir()
    (tmp_path / "config" / "global.yaml").write_text(
        "llm:\n  provider: openrouter\n  model: base\n  temperature: 0.7\n"
    )
    write_agent(
        tmp_path / "agents",
        "dev",
        "id: dev\nname: Dev\nllm:\n  model: override\n  temperature: 0.2\n",
    )
    return YamlRepository(config_dir=tmp_path / "config", agents_dir=tmp_path / "agents")


def _read(tmp_path: Path, rel: str) -> dict:
    return yaml.safe_load((tmp_path / rel).read_text())


def test_applies_nested_changes_in_global_layer(tmp_path: Path, repo: YamlRepository) -> None:
    uc = ApplyConfigChangesUseCase(repo, validate=MagicMock())

    r = uc.execute(layer=LayerName.GLOBAL, changes={"llm.model": "nuevo", "app.debug": True})

    g = _read(tmp_path, "config/global.yaml")
    assert g["llm"] == {"provider": "openrouter", "model": "nuevo", "temperature": 0.7}
    assert g["app"] == {"debug": True}
    assert r.changed == ["app.debug", "llm.model"] and r.inherited_fields == []


def test_inherit_deletes_key_from_agent_layer(tmp_path: Path, repo: YamlRepository) -> None:
    uc = ApplyConfigChangesUseCase(repo, validate=MagicMock())

    uc.execute(layer=LayerName.AGENT, agent_id="dev", changes={}, inherit=["llm.temperature"])

    a = _read(tmp_path, "agents/main/dev/config.yaml")
    assert a["llm"] == {"model": "override"}, "temperature vuelve a heredar de global"


def test_if_validator_rejects_layer_stays_as_it_was(tmp_path: Path, repo: YamlRepository) -> None:
    before = (tmp_path / "config" / "global.yaml").read_text()
    validate = MagicMock(
        side_effect=ValueError("llm.modle: clave desconocida. ¿Quisiste decir model?")
    )
    uc = ApplyConfigChangesUseCase(repo, validate=validate)

    with pytest.raises(InvalidConfigError, match="clave desconocida"):
        uc.execute(layer=LayerName.GLOBAL, changes={"llm.modle": "x"})

    assert yaml.safe_load((tmp_path / "config" / "global.yaml").read_text()) == yaml.safe_load(
        before
    )


def test_agent_layer_without_id_or_without_changes_is_usage_error(repo: YamlRepository) -> None:
    uc = ApplyConfigChangesUseCase(repo, validate=MagicMock())
    with pytest.raises(ValueError, match="requiere agent_id"):
        uc.execute(layer=LayerName.AGENT, changes={"llm.model": "x"})
    with pytest.raises(ValueError, match="Nada que aplicar"):
        uc.execute(layer=LayerName.GLOBAL, changes={})


def test_edit_is_not_blocked_by_an_issue_that_was_already_there(tmp_path: Path) -> None:
    """Una clave retirada que ya estaba en disco no impide guardar otra cosa."""
    repo = YamlRepository(config_dir=tmp_path / "config", agents_dir=tmp_path / "agents")
    repo.write_layer(LayerName.GLOBAL, {"llm": {"vieja": 1}})

    def validate() -> set[str]:
        return {k for k in repo.read_layer(LayerName.GLOBAL)["llm"] if k != "model"}

    use_case = ApplyConfigChangesUseCase(repo, validate)
    use_case.execute(layer=LayerName.GLOBAL, changes={"llm.model": "m"})
    assert repo.read_layer(LayerName.GLOBAL)["llm"]["model"] == "m"

    with pytest.raises(InvalidConfigError, match="nueva"):
        use_case.execute(layer=LayerName.GLOBAL, changes={"llm.nueva": 1})
    assert "nueva" not in repo.read_layer(LayerName.GLOBAL)["llm"]
