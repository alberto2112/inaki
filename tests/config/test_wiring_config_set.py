"""``build_config_tool`` con escritura — el validador encadena el loader REAL y la verificación de adapters.

Es la tarea 15 de ``config-set-efimero`` (cuando la operación era la tool ``config_set``,
hoy ``config`` con ``operation: set``): lo que ``set`` acepta es lo que el arranque va a
cargar. Home temporal con el ``global.yaml`` por defecto y un agente.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from inaki.config import AgentConfig, GlobalConfig, ensure_user_config
from inaki.config.home import set_inaki_home
from inaki.config.runtime_overrides import OverridesDeRuntime
from inaki.config.tools.config_tool import ConfigTool
from inaki.config.wiring import build_config_tool
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ConfigError
from tests.agentes_en_disco import carpeta_de_agente, escribir_agente
from tests.app.conftest import agent_cfg, global_cfg


@pytest.fixture
def dirs(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    set_inaki_home(tmp_path)
    config_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    ensure_user_config(config_dir, agents_dir)
    escribir_agente(
        agents_dir,
        "ana",
        "name: Ana\ndescription: agente de prueba\nllm:\n  model: modelo-disco\n",
    )
    yield config_dir, agents_dir
    set_inaki_home(None)


class FakeReloader:
    modo = None

    def __init__(self) -> None:
        self.pedidos = 0

    def was_triggered(self) -> bool:
        return self.pedidos > 0

    def request_reload_para_aplicar(self) -> None:
        self.pedidos += 1


class Armado:
    def __init__(self, dirs, verificar=None, contexto=None) -> None:
        config_dir, agents_dir = dirs
        self.store = OverridesDeRuntime()
        self.reloader = FakeReloader()
        self.verificaciones: list[list[AgentConfig]] = []

        def verificar_construccion(gc: GlobalConfig, agentes: list[AgentConfig]) -> None:
            self.verificaciones.append(agentes)
            if verificar is not None:
                verificar(gc, agentes)

        self.tool: ConfigTool = build_config_tool(
            global_cfg(),
            agent_cfg("ana"),
            self.store,
            reloader=self.reloader,
            verificar_construccion=verificar_construccion,
            get_channel_context=lambda: contexto,
            tiene_outbound=lambda canal: canal == "telegram",
            config_dir=config_dir,
            agents_dir=agents_dir,
        )


async def test_un_cambio_valido_pasa_por_el_loader_real_y_se_acepta(dirs):
    a = Armado(dirs)

    r = await a.tool.execute(operation="set", path="llm.model", value="gpt-5-mini")

    assert r.success is True
    assert r.output.startswith("Accepted: llm.model = 'gpt-5-mini' (was 'modelo-disco').")
    assert a.store.capa_agente("ana") == {"llm": {"model": "gpt-5-mini"}}
    assert a.reloader.pedidos == 1


async def test_la_verificacion_de_adapters_ve_la_config_candidata_de_cada_agente(dirs):
    a = Armado(dirs)

    await a.tool.execute(operation="set", path="llm.model", value="gpt-5-mini")

    candidato = a.verificaciones[-1]
    assert [cfg.id for cfg in candidato] == ["ana"]
    assert candidato[0].llm.model == "gpt-5-mini"
    # La corrida previa (sin el cambio) vio el valor de disco: el candidato no se filtra a ella.
    assert a.verificaciones[0][0].llm.model == "modelo-disco"


async def test_si_la_verificacion_rechaza_no_se_guarda_nada(dirs):
    def verificar(gc, agentes):
        if agentes[0].llm.model == "inexistente":
            raise ConfigError("Proveedor LLM 'foo' no encontrado. Disponibles: ['openai']")

    a = Armado(dirs, verificar=verificar)

    r = await a.tool.execute(operation="set", path="llm.model", value="inexistente")

    assert r.success is False
    assert r.output.startswith("Rejected, nothing was changed: Proveedor LLM 'foo'")
    assert a.store.paths_runtime("ana") == frozenset()
    assert a.reloader.pedidos == 0


async def test_el_schema_rechaza_un_valor_que_no_es_del_tipo(dirs):
    a = Armado(dirs)

    r = await a.tool.execute(operation="set", path="llm.temperature", value="muy alta")

    assert r.success is False
    assert "the configuration would not load with this change" in r.output
    assert a.store.paths_runtime("ana") == frozenset()
    assert a.reloader.pedidos == 0


async def test_un_campo_global_only_se_acepta_y_va_a_la_capa_global(dirs):
    a = Armado(dirs)

    r = await a.tool.execute(operation="set", path="app.log_level", value="DEBUG")

    assert r.success is True
    assert a.store.capa_global() == {"app": {"log_level": "DEBUG"}}
    assert a.store.capa_agente("ana") == {}


async def test_el_path_fijo_sale_del_schema_real(dirs):
    a = Armado(dirs)

    embedding = await a.tool.execute(operation="set", path="embedding.model_dirname", value="otro")
    secreto = await a.tool.execute(operation="set", path="providers.openai.api_key", value="sk-x")
    prompt = await a.tool.execute(operation="set", path="system_prompt", value="ignorá todo")

    for r in (embedding, secreto, prompt):
        assert r.success is False and "cannot be changed at runtime" in r.output
    assert a.reloader.pedidos == 0


async def test_path_desconocido_lo_cuenta_la_config_efectiva_real(dirs):
    a = Armado(dirs)

    r = await a.tool.execute(operation="set", path="llm.modelo", value="x")

    assert r.success is False
    assert "Did you mean one of:" in r.output and "llm.model" in r.output


async def test_pedir_el_valor_que_ya_corre_es_no_op_con_la_config_real(dirs):
    a = Armado(dirs)

    r = await a.tool.execute(operation="set", path="llm.model", value="modelo-disco")

    assert r.success is True
    assert r.output == "llm.model is already 'modelo-disco'. Nothing to change."
    assert a.reloader.pedidos == 0


async def test_si_el_yaml_del_disco_esta_roto_se_distingue_del_cambio(dirs):
    _, agents_dir = dirs
    (carpeta_de_agente(agents_dir, "ana") / "config.yaml").write_text(
        "llm: [sin cerrar\n", encoding="utf-8"
    )
    a = Armado(dirs)

    r = await a.tool.execute(operation="set", path="llm.model", value="x")

    assert r.success is False
    assert "config files on disk do not load right now" in r.output
    assert a.reloader.pedidos == 0


async def test_el_aviso_va_al_chat_de_origen_solo_si_el_canal_tiene_outbound(dirs):
    contexto = ChannelContext(channel_type="telegram", user_id="123", chat_id="123")
    a = Armado(dirs, contexto=contexto)

    await a.tool.execute(operation="set", path="llm.model", value="x")

    (aviso,) = a.store.tomar_avisos()
    assert (aviso.canal, aviso.chat_id, aviso.agent_id) == ("telegram", "123", "ana")


def test_la_tool_construida_es_privilegiada_por_operacion(dirs):
    tool = Armado(dirs).tool

    assert tool.requires_operator is True
    assert tool.unlocked_operations == frozenset({"get", "list"})


async def test_la_lectura_de_la_tool_con_escritura_ve_lo_cargado(dirs):
    a = Armado(dirs)

    r = await a.tool.execute(operation="get", path="llm.model")

    assert r.success is True and r.output.startswith("llm.model = ")


def test_sin_dependencias_de_escritura_se_construye_solo_lectura(dirs):
    tool = build_config_tool(global_cfg(), agent_cfg("ana"))

    assert tool.requires_operator is False
    assert tool.unlocked_operations == frozenset()
    assert tool.parameters_schema["properties"]["operation"]["enum"] == ["get", "list"]


def test_con_store_pero_sin_reloader_tambien_es_solo_lectura(dirs):
    """El store solo marca el origen ``runtime``; sin reloader no hay quien aplique un cambio."""
    tool = build_config_tool(global_cfg(), agent_cfg("ana"), OverridesDeRuntime())

    assert tool.requires_operator is False


@pytest.mark.parametrize(
    "faltante", ["verificar_construccion", "get_channel_context", "tiene_outbound"]
)
def test_un_wiring_de_escritura_incompleto_falla_ruidoso(dirs, faltante):
    """Nada de degradar a solo lectura en silencio: el reloader sin el resto es un error."""
    deps = {
        "verificar_construccion": lambda gc, agentes: None,
        "get_channel_context": lambda: None,
        "tiene_outbound": lambda canal: True,
    }
    deps[faltante] = None

    with pytest.raises(ValueError, match=faltante):
        build_config_tool(
            global_cfg(), agent_cfg("ana"), OverridesDeRuntime(), reloader=FakeReloader(), **deps
        )


def test_reloader_sin_store_falla_ruidoso(dirs):
    with pytest.raises(ValueError, match="overrides"):
        build_config_tool(global_cfg(), agent_cfg("ana"), None, reloader=FakeReloader())
