"""El turno (y ``inspect``) leen el digest de SU agente, no el de otro con el mismo scope.

Cada agente tiene su carpeta (``agents/main/<id>/``) y el digest de una entidad vive dentro.
"""

from __future__ import annotations

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.identity import IdentityScope


@pytest.fixture
def own_dir(tmp_path):
    return tmp_path / "agents" / "main" / "test"


@pytest.fixture
def other_dir(tmp_path):
    return tmp_path / "agents" / "main" / "otro"


@pytest.fixture
def uc(
    own_dir,
    agent_config,
    mock_llm,
    mock_memory,
    mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
):
    mock_history.load_identity.return_value = None
    mock_skills.list_all.return_value = []
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config, agent_dir=str(own_dir)),
    )


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_read_digest_reads_agent_file(uc, own_dir, other_dir) -> None:
    _write(own_dir / "groups" / "telegram" / "1" / "digest.md", "mio")
    _write(other_dir / "groups" / "telegram" / "1" / "digest.md", "ajeno")

    assert uc._read_digest(IdentityScope("telegram", "1")) == "mio"


def test_read_digest_of_a_linked_user_reads_people_folder(uc, own_dir, other_dir) -> None:
    _write(own_dir / "people" / "alberto" / "digest.md", "mio")
    _write(other_dir / "people" / "alberto" / "digest.md", "ajeno")

    assert uc._read_digest(IdentityScope("user", "alberto")) == "mio"


def test_read_digest_without_entity_folder_is_empty(uc) -> None:
    assert uc._read_digest(IdentityScope("", "")) == ""


async def test_inspect_reads_agent_digest(uc, own_dir, other_dir) -> None:
    _write(own_dir / "groups" / "telegram" / "1" / "digest.md", "mio")
    _write(other_dir / "groups" / "telegram" / "1" / "digest.md", "ajeno")

    result = await uc.inspect("hola", channel="telegram", chat_id="1")

    assert result.memory_digest == "mio"
