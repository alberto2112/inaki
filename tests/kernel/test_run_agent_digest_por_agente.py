"""El turno (y ``inspect``) leen el digest de SU agente, no el de otro con el mismo scope."""

from __future__ import annotations

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.run_agent import RunAgentUseCase


@pytest.fixture
def uc(
    tmp_path,
    agent_config,
    mock_llm,
    mock_memory,
    mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
):
    settings = build_run_agent_settings(agent_config)
    memoria = settings.memory.model_copy(
        update={
            "digest_template": str(tmp_path / "digest_{agent_id}_{channel}_{chat_id}.md"),
        }
    )
    mock_history.load_identity.return_value = None
    mock_skills.list_all.return_value = []
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=settings.model_copy(update={"memory": memoria}),
    )


def test_read_digest_lee_el_fichero_del_agente(uc, tmp_path) -> None:
    propio = tmp_path / f"digest_{uc._settings.agent_id}_telegram_1.md"
    propio.write_text("mio", encoding="utf-8")
    (tmp_path / "digest_otro_telegram_1.md").write_text("ajeno", encoding="utf-8")

    assert uc._read_digest(channel="telegram", chat_id="1") == "mio"


async def test_inspect_lee_el_digest_del_agente(uc, tmp_path) -> None:
    (tmp_path / f"digest_{uc._settings.agent_id}_telegram_1.md").write_text("mio", encoding="utf-8")
    (tmp_path / "digest_otro_telegram_1.md").write_text("ajeno", encoding="utf-8")

    resultado = await uc.inspect("hola", channel="telegram", chat_id="1")

    assert resultado.memory_digest == "mio"
