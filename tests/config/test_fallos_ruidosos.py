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
from tests.agentes_en_disco import carpeta_de_agente, escribir_agente

# ---------------------------------------------------------------------------
# Claves desconocidas: el typo se nombra y se sugiere el campo correcto
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "modelo, typo, esperado",
    [
        (LLMConfig, "temperatura", "temperature"),
        (LLMConfig, "timeout", "timeout_seconds"),
        (TelegramChannelConfig, "reaction", "reactions"),
        (SchedulerConfig, "enable", "enabled"),
    ],
)
def test_una_clave_parecida_sugiere_la_correcta(modelo: type, typo: str, esperado: str) -> None:
    with pytest.raises(ValidationError) as exc:
        modelo(**{typo: "x"})

    mensaje = str(exc.value)
    assert typo in mensaje
    assert f"¿Quisiste decir '{esperado}'?" in mensaje


def test_una_clave_sin_parecido_lista_las_validas() -> None:
    with pytest.raises(ValidationError) as exc:
        LLMConfig(zzz_inventado=1)  # type: ignore[call-arg]

    mensaje = str(exc.value)
    assert "zzz_inventado" in mensaje
    assert "Claves válidas:" in mensaje
    assert "temperature" in mensaje


def test_todo_el_schema_rechaza_lo_desconocido() -> None:
    """No es caso por caso: la base lo aplica a los 37 modelos."""
    import inspect

    from pydantic import BaseModel

    import inaki.config.schema as schema

    modelos = [
        c
        for _, c in inspect.getmembers(schema, inspect.isclass)
        if issubclass(c, BaseModel) and c.__module__ == schema.__name__
    ]
    sin_forbid = [c.__name__ for c in modelos if c.model_config.get("extra") != "forbid"]

    assert not sin_forbid, f"modelos que aún tragan claves desconocidas: {sin_forbid}"


def test_el_bloque_anidado_tambien_valida() -> None:
    """El rechazo no se queda en el nivel top: baja por los sub-modelos."""
    with pytest.raises(ValidationError, match="consolidation"):
        MemoriesConfig(consolidation={"enable": True})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Un agente inválido aborta el arranque
# ---------------------------------------------------------------------------


def _home(tmp_path: Path, agente: str) -> tuple[Path, Path]:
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
    escribir_agente(agents_dir, "dev", agente)
    return cfg_dir, agents_dir


def test_un_typo_en_el_agente_aborta_nombrando_el_fichero(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\nllm:\n  temperatura: 0.9\n")
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("dev", agents_dir, global_raw)

    mensaje = str(exc.value)
    assert "dev" in mensaje
    assert "main/dev" in mensaje, "el operador necesita saber qué fichero abrir"
    assert "temperatura" in mensaje


def test_un_typo_de_bloque_global_en_el_agente_sugiere_y_lo_ubica(tmp_path: Path) -> None:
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

    mensaje = str(exc.value)
    assert "schedulr" in mensaje
    assert "¿Quisiste decir 'scheduler'?" in mensaje
    assert "GLOBAL" in mensaje, "corregir el typo no alcanza: el bloque tampoco va acá"
    assert "config/global.yaml" in mensaje, "hay que decir dónde SÍ va"


def test_una_clave_obligatoria_que_falta_se_nombra_como_tal(tmp_path: Path) -> None:
    """Un sub-agente sin `description` aborta nombrando la clave Y su carpeta.

    Leído pelado (`dev: 'description'`) no distingue si la clave sobra, falta o
    está mal escrita — tres arreglos distintos para el mismo texto.
    """
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\n")
    escribir_agente(agents_dir, "worker", "name: Worker\n", sub=True)
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("worker", agents_dir, global_raw, es_sub=True)

    mensaje = str(exc.value)
    assert "le falta `description`" in mensaje
    assert "worker" in mensaje
    assert "SOUL.md" in mensaje


def test_un_agente_que_no_existe_sigue_devolviendo_none(tmp_path: Path) -> None:
    """No confundir "no está" con "está roto": preguntar por un agente
    inexistente es legítimo y no debe abortar nada."""
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\n")
    _, global_raw = load_global_config(cfg_dir)

    assert load_agent_config("fantasma", agents_dir, global_raw) is None


def test_un_typo_en_el_global_tambien_aborta(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text("llm:\n  max_token: 100\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="max_token"):
        load_global_config(cfg_dir)


# ---------------------------------------------------------------------------
# Lo que se degrada a propósito sigue degradando
# ---------------------------------------------------------------------------


def test_el_wiring_de_fotos_degrada_y_dice_que_capacidad_queda_muda(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """El stack de visión es una dependencia externa pesada: que falte no puede
    tumbar el daemon entero, pero el operador tiene que enterarse de QUÉ perdió."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from inaki.app.assembly import _wire_photos

    borrador = SimpleNamespace(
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
        _wire_photos(borrador, global_config, harness)  # type: ignore[arg-type]

    assert borrador.process_photo is None, "sin use case: las fotos de ese agente no se analizan"
    borrador.tools.register.assert_not_called()
    assert "DESHABILITADO" in caplog.text, (
        f"el operador tiene que leer QUÉ capacidad perdió; dijo: {caplog.text!r}"
    )
    assert "inaki" in caplog.text, "y de qué agente"
    assert "falta el modelo ONNX" in caplog.text, "y la causa original"


def test_un_id_declarado_en_config_yaml_aborta_nombrando_el_fichero(tmp_path: Path) -> None:
    """El id es el nombre de la carpeta: declararlo en `config.yaml` crearía dos identidades.

    Antes el YAML podía declarar un `id` distinto del nombre del fichero y el
    sub-agente se anunciaba bajo un id que `get_sub_agent_raw` no resolvía. Con
    carpetas, la fuente es una sola y declarar otra tiene que abortar en la carga.
    """
    cfg_dir, agents_dir = _home(tmp_path, "name: Dev\ndescription: d\n")
    carpeta = escribir_agente(agents_dir, "consultor", "name: C\ndescription: d\n")
    (carpeta / "config.yaml").write_text("id: consultor_frances\n", encoding="utf-8")
    assert carpeta == carpeta_de_agente(agents_dir, "consultor")
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("consultor", agents_dir, global_raw)

    mensaje = str(exc.value)
    assert "config.yaml" in mensaje
    assert "id" in mensaje and "nombre de la carpeta" in mensaje
