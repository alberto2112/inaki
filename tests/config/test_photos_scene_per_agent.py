"""``photos.scene`` se pisa por agente; el resto de ``photos`` es del arnés.

La escena (vendor, modelo, prompt, credencial) ya se construía POR AGENTE —
``build_photos_for_agent`` arma un describer por agente—, pero se alimentaba solo
del global: un ``photos.scene`` en el ``config.yaml`` de un agente abortaba la carga como
"config de nivel GLOBAL". ``faces`` (un solo modelo en RAM, un solo ``faces.db``),
``dedup`` (un solo job) y ``enabled`` (los singletons se cargan o no) siguen
siendo del arnés: declararlos en un agente aborta nombrando EL CAMPO, no el bloque.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from inaki.config import load_agent_config, load_global_config
from inaki.config.loader import global_only_fields
from inaki.config.runtime_overrides import target_of
from inaki.perception.adapters.scene.deepseek_describer import DeepSeekSceneDescriberAdapter
from inaki.perception.wiring import PhotosSingletons, build_photos_for_agent
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent

_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
    "photos:\n"
    "  scene: {provider: anthropic, model: claude-haiku, prompt_template: global}\n"
    "  faces: {model: buffalo_sc}\n"
)
_AGENT = "id: dev\nname: Dev\ndescription: d\n"


def _home(tmp_path: Path, agent: str, global_yaml: str = _GLOBAL) -> tuple[Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    agents_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(global_yaml, encoding="utf-8")
    write_agent(agents_dir, "dev", agent)
    return cfg_dir, agents_dir


def _load(tmp_path: Path, agent: str, global_yaml: str = _GLOBAL, runtime=None):
    cfg_dir, agents_dir = _home(tmp_path, agent, global_yaml)
    _, global_raw = load_global_config(cfg_dir)
    return load_agent_config("dev", agents_dir, global_raw, runtime=runtime)


# ---------------------------------------------------------------------------
# Carga: el agente pisa campo a campo la escena del global
# ---------------------------------------------------------------------------


def test_agent_overrides_scene_field_by_field(tmp_path: Path) -> None:
    cfg = _load(tmp_path, _AGENT + "photos:\n  scene: {prompt_template: federico}\n")

    assert cfg is not None and cfg.photos is not None
    assert cfg.photos.scene.prompt_template == "federico"
    # Lo que no declaró lo hereda del global: el merge de siempre.
    assert cfg.photos.scene.provider == "anthropic"
    assert cfg.photos.scene.model == "claude-haiku"


def test_without_block_agent_inherits_global_scene(tmp_path: Path) -> None:
    cfg = _load(tmp_path, _AGENT)

    assert cfg is not None and cfg.photos is not None
    assert cfg.photos.scene.prompt_template == "global"


def test_without_photos_at_any_level_agent_does_not_invent_block(tmp_path: Path) -> None:
    """``None`` como ``transcription``: un default acá aparecería en ``config show``
    como config efectiva de un pipeline que no existe."""
    without_photos = _GLOBAL.split("photos:")[0]
    cfg = _load(tmp_path, _AGENT, without_photos)

    assert cfg is not None
    assert cfg.photos is None


@pytest.mark.parametrize(
    "block, field",
    [
        ("faces:\n    model: buffalo_l\n", "faces"),
        ("dedup:\n    enabled: false\n", "dedup"),
        ("enabled: false\n", "enabled"),
    ],
)
def test_harness_setting_in_agent_aborts_naming_the_field(
    tmp_path: Path, block: str, field: str
) -> None:
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, _AGENT + "photos:\n  " + block)

    message = str(exc.value)
    assert "main/dev" in message, "el operador necesita saber qué fichero abrir"
    assert f"photos.{field}" in message, "se nombra el campo, no el bloque entero"
    assert "GLOBAL" in message and "config/global.yaml" in message
    assert "photos.scene" in message, "hay que decir qué SÍ se puede pisar por agente"


def test_typo_under_agent_photos_is_not_swallowed(tmp_path: Path) -> None:
    """Filtrar los campos del arnés no puede volverse un filtro que tira lo desconocido."""
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, _AGENT + "photos:\n  scen:\n    model: x\n")

    assert "scen" in str(exc.value)


def test_harness_runtime_override_in_agent_aborts(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, _AGENT, runtime={"photos": {"faces": {"model": "buffalo_l"}}})

    assert "photos.faces" in str(exc.value)


# ---------------------------------------------------------------------------
# Derivado del schema, no de una lista
# ---------------------------------------------------------------------------


def test_global_only_fields_come_from_schema() -> None:
    assert global_only_fields("photos") == frozenset({"enabled", "faces", "dedup"})
    # Bloques donde la vista del agente cubre todo el global: nada que filtrar.
    assert global_only_fields("delegation") == frozenset()
    assert global_only_fields("llm") == frozenset()


@pytest.mark.parametrize(
    "path, target",
    [
        ("photos.scene.model", "agente"),
        ("photos.faces.model", "global"),
        ("photos.dedup.schedule", "global"),
        ("llm.model", "agente"),
        ("scheduler.enabled", "global"),
    ],
)
def test_config_set_sends_each_photos_field_to_its_layer(path: str, target: str) -> None:
    """Un ``set`` de ``photos.faces.*`` en la capa del agente se filtraría en silencio."""
    assert target_of(path) == target


# ---------------------------------------------------------------------------
# Wiring: el describer de cada agente sale de SU escena
# ---------------------------------------------------------------------------


def test_agent_describer_uses_its_scene_not_the_global_one(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(
        tmp_path,
        _AGENT + "photos:\n  scene: {provider: deepseek, model: deepseek-flash, api_key: k}\n",
    )
    global_cfg, global_raw = load_global_config(cfg_dir)
    agent = load_agent_config("dev", agents_dir, global_raw)
    assert agent is not None and global_cfg.photos is not None

    assembled = build_photos_for_agent(
        agent,
        global_cfg.photos,
        PhotosSingletons(vision=MagicMock(), face_registry=MagicMock()),
        get_channel_context=lambda: None,
    )

    describer = assembled.process_photo._scene_describer
    assert isinstance(describer, DeepSeekSceneDescriberAdapter), "el global dice anthropic"
