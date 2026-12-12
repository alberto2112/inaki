"""Instrucciones de conversación que aporta el canal dueño del scope ``(channel, chat_id)``."""

from __future__ import annotations

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase


class FuenteFalsa:
    def __init__(self, textos: dict[str, str] | None = None, error: Exception | None = None):
        self._textos = textos or {}
        self._error = error
        self.pedidos: list[str] = []

    async def instrucciones(self, chat_id: str) -> str:
        self.pedidos.append(chat_id)
        if self._error is not None:
            raise self._error
        return self._textos.get(chat_id, "")


@pytest.fixture
def uc(mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config):
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    mock_llm.complete.return_value = LLMResponse.of_text("ok")
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )


def _prompt(mock_llm) -> str:
    return mock_llm.complete.call_args.args[1]


async def test_las_instrucciones_del_canal_entran_en_el_system_prompt(uc, mock_llm) -> None:
    fuente = FuenteFalsa({"s1": "Respondé siempre en inglés."})
    uc.registrar_instrucciones_de_canal("gateway", fuente)

    await uc.execute("hola", channel="gateway", chat_id="s1")

    prompt = _prompt(mock_llm)
    assert "## Instructions for this conversation" in prompt
    assert "Respondé siempre en inglés." in prompt
    assert fuente.pedidos == ["s1"]


async def test_otro_canal_no_consulta_la_fuente_ni_recibe_la_seccion(uc, mock_llm) -> None:
    fuente = FuenteFalsa({"s1": "Respondé siempre en inglés."})
    uc.registrar_instrucciones_de_canal("gateway", fuente)

    await uc.execute("hola", channel="telegram", chat_id="s1")

    assert "Instructions for this conversation" not in _prompt(mock_llm)
    assert fuente.pedidos == []


async def test_sin_instrucciones_no_hay_seccion(uc, mock_llm) -> None:
    uc.registrar_instrucciones_de_canal("gateway", FuenteFalsa({"s1": "   "}))

    await uc.execute("hola", channel="gateway", chat_id="s1")

    assert "Instructions for this conversation" not in _prompt(mock_llm)


async def test_una_fuente_que_falla_no_rompe_el_turno(uc, mock_llm) -> None:
    uc.registrar_instrucciones_de_canal("gateway", FuenteFalsa(error=RuntimeError("db caída")))

    respuesta = await uc.execute("hola", channel="gateway", chat_id="s1")

    assert respuesta == "ok"
    assert "Instructions for this conversation" not in _prompt(mock_llm)


async def test_las_secciones_extra_existentes_se_conservan(uc, mock_llm) -> None:
    uc.set_extra_system_sections(["SECCION-DISCOVERY"])
    uc.registrar_instrucciones_de_canal("gateway", FuenteFalsa({"s1": "Sé breve."}))

    await uc.execute("hola", channel="gateway", chat_id="s1")

    prompt = _prompt(mock_llm)
    assert "SECCION-DISCOVERY" in prompt
    assert prompt.index("SECCION-DISCOVERY") < prompt.index("Sé breve.")
