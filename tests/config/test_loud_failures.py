"""Guard de la Fase 4: la config que está mal se hace notar.

Cada test de acá cubre un fallo que ANTES era silencioso — un default puesto por
detrás, un agente que desaparecía del registry, un typo tragado. El invariante
del repo es que un arranque que no puede fallar es un arranque que no se puede
diagnosticar; estos son sus casos concretos en el subsistema de config.

La contracara también se testea: lo que se degrada a propósito (el stack de
visión) tiene que seguir degradando, y decir qué capacidad queda muda.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from inaki.channels.telegram.config import TelegramChannelConfig
from inaki.config import (
    LLMConfig,
    MemoriesConfig,
    SchedulerConfig,
    load_agent_config,
    load_global_config,
)
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import agent_dir, write_agent

# ---------------------------------------------------------------------------
# Claves desconocidas: el typo se nombra y se sugiere el campo correcto
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model, typo, expected",
    [
        (LLMConfig, "temperatura", "temperature"),
        (LLMConfig, "timeout", "timeout_seconds"),
        (TelegramChannelConfig, "reaction", "reactions"),
        (SchedulerConfig, "enable", "enabled"),
    ],
)
def test_similar_key_suggests_the_correct_one(model: type, typo: str, expected: str) -> None:
    with pytest.raises(ValidationError) as exc:
        model(**{typo: "x"})

    message = str(exc.value)
    assert typo in message
    assert f"¿Quisiste decir '{expected}'?" in message


def test_key_without_similarity_lists_valid_ones() -> None:
    with pytest.raises(ValidationError) as exc:
        LLMConfig(zzz_inventado=1)  # type: ignore[call-arg]

    message = str(exc.value)
    assert "zzz_inventado" in message
    assert "Claves válidas:" in message
    assert "temperature" in message


def test_whole_schema_rejects_unknown() -> None:
    """No es caso por caso: la base lo aplica a los 37 modelos."""
    import inspect

    from pydantic import BaseModel

    import inaki.config.schema as schema

    models = [
        c
        for _, c in inspect.getmembers(schema, inspect.isclass)
        if issubclass(c, BaseModel) and c.__module__ == schema.__name__
    ]
    without_forbid = [c.__name__ for c in models if c.model_config.get("extra") != "forbid"]

    assert not without_forbid, f"modelos que aún tragan claves desconocidas: {without_forbid}"


def test_nested_block_also_validates() -> None:
    """El rechazo no se queda en el nivel top: baja por los sub-modelos."""
    with pytest.raises(ValidationError, match="consolidation"):
        MemoriesConfig(consolidation={"enable": True})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Un agente inválido aborta el arranque
# ---------------------------------------------------------------------------


def _home(tmp_path: Path, agent: str) -> tuple[Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    agents_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(
        "app: {name: Test}\n"
        "llm: {provider: groq, model: m}\n"
        "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
        "memories: {db_filename: ':memory:'}\n"
        "chat_history: {db_filename: /tmp/h.db}\n",
        encoding="utf-8",
    )
    write_agent(agents_dir, "dev", agent)
    return cfg_dir, agents_dir


def test_typo_in_agent_aborts_naming_the_file(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\nllm:\n  temperatura: 0.9\n")
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("dev", agents_dir, global_raw)

    message = str(exc.value)
    assert "dev" in message
    assert "main/dev" in message, "el operador necesita saber qué fichero abrir"
    assert "temperatura" in message


def test_global_block_typo_in_agent_suggests_and_locates_it(tmp_path: Path) -> None:
    """`schedulr:` en un agente no matcheaba contra NADA y salía pelado.

    La rama de bloques globales exige match EXACTO y las candidatas de `difflib`
    son los campos del agente (que no incluyen `scheduler`, tier harness-global):
    el typo caía justo entre las dos y el operador se quedaba sin la corrección
    y sin saber que, bien escrito, ese bloque tampoco va en el agente.
    """
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\nschedulr:\n  enabled: true\n")
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("dev", agents_dir, global_raw)

    message = str(exc.value)
    assert "schedulr" in message
    assert "¿Quisiste decir 'scheduler'?" in message
    assert "GLOBAL" in message, "corregir el typo no alcanza: el bloque tampoco va acá"
    assert "config/global.yaml" in message, "hay que decir dónde SÍ va"


def test_missing_required_key_is_named_as_such(tmp_path: Path) -> None:
    """Un sub-agente sin `description` aborta nombrando la clave Y su carpeta.

    Leído pelado (`dev: 'description'`) no distingue si la clave sobra, falta o
    está mal escrita — tres arreglos distintos para el mismo texto.
    """
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\n")
    write_agent(agents_dir, "worker", "name: Worker\n", sub=True)
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("worker", agents_dir, global_raw, is_sub=True)

    message = str(exc.value)
    assert "le falta `description`" in message
    assert "worker" in message
    assert "SOUL.md" in message


def test_nonexistent_agent_still_returns_none(tmp_path: Path) -> None:
    """No confundir "no está" con "está roto": preguntar por un agente
    inexistente es legítimo y no debe abortar nada."""
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\n")
    _, global_raw = load_global_config(cfg_dir)

    assert load_agent_config("fantasma", agents_dir, global_raw) is None


def test_typo_in_global_also_aborts(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text("llm:\n  max_token: 100\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="max_token"):
        load_global_config(cfg_dir)


# ---------------------------------------------------------------------------
# Lo que se degrada a propósito sigue degradando
# ---------------------------------------------------------------------------


def test_photos_wiring_degrades_and_says_which_capability_goes_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """El stack de visión es una dependencia externa pesada: que falte no puede
    tumbar el daemon entero, pero el operador tiene que enterarse de QUÉ perdió."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from inaki.app.assembly import _wire_photos

    draft = SimpleNamespace(
        cfg=SimpleNamespace(id="inaki"), tools=MagicMock(), process_photo=None, tracer=None
    )
    harness = SimpleNamespace(photos=MagicMock())
    global_config = MagicMock()
    global_config.photos.enabled = True

    # El describer de escena es lo que puede faltar en el host (modelo ONNX,
    # InsightFace): que reviente al armar las fotos del agente es el caso real
    # que se degrada.
    with (
        patch(
            "inaki.app.assembly.build_photos_for_agent",
            side_effect=RuntimeError("falta el modelo ONNX"),
        ),
        caplog.at_level("ERROR"),
    ):
        _wire_photos(draft, global_config, harness)  # type: ignore[arg-type]

    assert draft.process_photo is None, "sin use case: las fotos de ese agente no se analizan"
    draft.tools.register.assert_not_called()
    assert "DESHABILITADO" in caplog.text, (
        f"el operador tiene que leer QUÉ capacidad perdió; dijo: {caplog.text!r}"
    )
    assert "inaki" in caplog.text, "y de qué agente"
    assert "falta el modelo ONNX" in caplog.text, "y la causa original"


def test_id_declared_in_config_yaml_aborts_naming_the_file(tmp_path: Path) -> None:
    """El id es el nombre de la carpeta: declararlo en `config.yaml` crearía dos identidades.

    Antes el YAML podía declarar un `id` distinto del nombre del fichero y el
    sub-agente se anunciaba bajo un id que `get_sub_agent_raw` no resolvía. Con
    carpetas, la fuente es una sola y declarar otra tiene que abortar en la carga.
    """
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\n")
    directory = write_agent(agents_dir, "consultor", "name: C\ndescription: d\n")
    (directory / "config.yaml").write_text("id: consultor_frances\n", encoding="utf-8")
    assert directory == agent_dir(agents_dir, "consultor")
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("consultor", agents_dir, global_raw)

    message = str(exc.value)
    assert "config.yaml" in message
    assert "id" in message and "nombre de la carpeta" in message
