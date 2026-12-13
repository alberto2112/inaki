"""Memoria caliente e instrucciones de canal que ve el turno (``user-data-layout``).

Todo se comprueba por la interfaz pública: ``execute`` y el system prompt que recibe
el LLM. Layout dentro de la carpeta del agente (``memory.agent_dir``):

  - ``channels/<channel_type>.md``  instrucciones del operador, solo de ESE tipo de canal
  - ``people/<slug>/hot.md``        identidad ``("user", slug)``: igual desde cualquier canal
  - ``groups/<canal>/<chat>/hot.md`` cualquier otra identidad (un grupo)

``{{MEMORY.HOT_FILE}}`` es la ruta absoluta de ese ``hot.md`` (la misma que se lee) y
queda literal si el turno no tiene carpeta de entidad. ``~/.inaki/users/`` ya no se lee.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.channel_context import ChannelContext
from inaki.shared.identity import IdentityScope

HOT_VAR = "{{MEMORY.HOT_FILE}}"


@pytest.fixture
def agent_dir(tmp_path: Path) -> Path:
    path = tmp_path / "agents" / "main" / "test"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def make_uc(
    agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
) -> Callable[..., RunAgentUseCase]:
    def _make(agent_dir: Path | str = "", system_prompt: str = "BASE") -> RunAgentUseCase:
        settings = build_run_agent_settings(agent_config, agent_dir=str(agent_dir))
        return RunAgentUseCase(
            llm=mock_llm,
            memory=mock_memory,
            embedder=mock_embedder,
            skills=mock_skills,
            history=mock_history,
            tools=mock_tools,
            settings=settings.model_copy(update={"system_prompt": system_prompt}),
        )

    return _make


@pytest.fixture
def uc(make_uc, agent_dir) -> RunAgentUseCase:
    return make_uc(agent_dir)


async def _prompt(uc: RunAgentUseCase, **kwargs) -> str:
    """System prompt que el turno entrega al tool loop."""
    seen: list[str] = []

    async def spy_loop(*_a, **kw) -> str:
        seen.append(kw["system_prompt"])
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=spy_loop):
        await uc.execute("hola", **kwargs)
    assert len(seen) == 1
    # El kernel añade al final la sección fija de aclaraciones en vuelo: no es parte
    # de lo que estos tests comprueban.
    return seen[0].split("## In-flight user clarifications")[0].rstrip()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cli_ctx() -> ChannelContext:
    return ChannelContext(channel_type="cli", user_id="local")


def _telegram_ctx(chat_id: str = "42") -> ChannelContext:
    return ChannelContext(channel_type="telegram", user_id="9", chat_id=chat_id)


def _gateway_ctx() -> ChannelContext:
    return ChannelContext(channel_type="gateway", user_id="app", chat_id="s1")


ALBERTO = IdentityScope("user", "alberto")


# --- S1: el mismo hot.md desde cualquier canal -----------------------------------


@pytest.mark.parametrize(
    ("channel", "chat_id", "ctx"),
    [
        ("telegram", "42", _telegram_ctx()),
        ("gateway", "s1", _gateway_ctx()),
        ("cli", "local", _cli_ctx()),
    ],
)
async def test_linked_user_hot_memory_is_the_same_from_any_channel(
    uc, agent_dir, channel, chat_id, ctx
):
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")

    prompt = await _prompt(uc, channel=channel, chat_id=chat_id, ctx=ctx, identity=ALBERTO)

    assert "HOT-DE-ALBERTO" in prompt


async def test_hot_memory_of_another_person_is_not_read(uc, agent_dir):
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")
    _write(agent_dir / "people" / "marta" / "hot.md", "HOT-DE-MARTA")

    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    assert "HOT-DE-ALBERTO" in prompt
    assert "HOT-DE-MARTA" not in prompt


async def test_saved_identity_of_the_conversation_picks_the_person(uc, agent_dir, mock_history):
    """Sin identidad explícita (scheduler, ``[bg-N]``) manda la ya guardada."""
    mock_history.load_identity.return_value = ALBERTO
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")

    prompt = await _prompt(uc, channel="telegram", chat_id="42", ctx=_telegram_ctx())

    assert "HOT-DE-ALBERTO" in prompt


# --- S2: grupos -----------------------------------------------------------------


async def test_telegram_group_reads_its_groups_folder(uc, agent_dir):
    _write(agent_dir / "groups" / "telegram" / "-100123" / "hot.md", "HOT-DEL-GRUPO")
    _write(agent_dir / "groups" / "telegram" / "-100999" / "hot.md", "HOT-OTRO-GRUPO")

    prompt = await _prompt(
        uc,
        channel="telegram",
        chat_id="-100123",
        ctx=_telegram_ctx("-100123"),
        identity=IdentityScope("telegram", "-100123"),
    )

    assert "HOT-DEL-GRUPO" in prompt
    assert "HOT-OTRO-GRUPO" not in prompt


async def test_conversation_without_identity_uses_its_own_scope(uc, agent_dir):
    _write(agent_dir / "groups" / "telegram" / "-100123" / "hot.md", "HOT-DEL-GRUPO")

    prompt = await _prompt(uc, channel="telegram", chat_id="-100123", ctx=_telegram_ctx("-100123"))

    assert "HOT-DEL-GRUPO" in prompt


async def test_same_chat_id_in_another_channel_is_another_folder(uc, agent_dir):
    _write(agent_dir / "groups" / "telegram" / "42" / "hot.md", "HOT-TELEGRAM")
    _write(agent_dir / "groups" / "gateway" / "42" / "hot.md", "HOT-GATEWAY")

    prompt = await _prompt(uc, channel="gateway", chat_id="42", ctx=_gateway_ctx())

    assert "HOT-GATEWAY" in prompt
    assert "HOT-TELEGRAM" not in prompt


# --- S3: instrucciones de canal ---------------------------------------------------


async def test_channel_instructions_come_before_the_hot_memory(uc, agent_dir):
    _write(agent_dir / "channels" / "telegram.md", "SIN-TABLAS")
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")

    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    assert "SIN-TABLAS\n\nHOT-DE-ALBERTO" in prompt


async def test_channel_instructions_alone_without_hot_memory(uc, agent_dir):
    _write(agent_dir / "channels" / "telegram.md", "SIN-TABLAS")

    prompt = await _prompt(uc, channel="telegram", chat_id="42", ctx=_telegram_ctx())

    assert "SIN-TABLAS" in prompt


async def test_channel_instructions_apply_only_to_their_channel_type(uc, agent_dir):
    _write(agent_dir / "channels" / "telegram.md", "SIN-TABLAS")
    _write(agent_dir / "channels" / "cli.md", "INSTR-CLI")
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")

    prompt = await _prompt(
        uc, channel="gateway", chat_id="s1", ctx=_gateway_ctx(), identity=ALBERTO
    )

    assert "SIN-TABLAS" not in prompt
    assert "INSTR-CLI" not in prompt
    assert "HOT-DE-ALBERTO" in prompt


async def test_channel_instructions_need_a_channel_context(uc, agent_dir):
    """Un turno sin ``ChannelContext`` (trigger del scheduler) no tiene tipo de canal."""
    _write(agent_dir / "channels" / "telegram.md", "SIN-TABLAS")

    prompt = await _prompt(uc, channel="telegram", chat_id="42")

    assert "SIN-TABLAS" not in prompt


async def test_missing_files_inject_nothing(uc):
    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    assert prompt.strip() == "BASE"


# --- Sin carpeta de entidad ---------------------------------------------------------


async def test_cli_without_identity_has_no_hot_memory(uc, agent_dir):
    """Clave ``("", "")``: CLI sin ``cli.user`` — no hay carpeta, nada que inyectar."""
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")
    _write(agent_dir / "groups" / "cli" / "local" / "hot.md", "HOT-CLI")

    prompt = await _prompt(uc, ctx=_cli_ctx())

    assert "HOT-DE-ALBERTO" not in prompt
    assert "HOT-CLI" not in prompt


@pytest.mark.parametrize("agent_folder", ["", None])
async def test_agent_without_folder_injects_nothing(make_uc, agent_dir, agent_folder):
    """Un sub-agente no tiene carpeta de entidad: ni caliente ni instrucciones de canal."""
    _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")
    _write(agent_dir / "channels" / "telegram.md", "SIN-TABLAS")
    uc = make_uc(agent_folder or "")

    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    assert prompt.strip() == "BASE"


@pytest.mark.parametrize("malicious", ["../etc", "a/b", "a\\b", ".."])
async def test_unsafe_chat_id_does_not_escape_the_agent_folder(uc, agent_dir, malicious):
    _write(agent_dir.parent / "etc" / "hot.md", "FUERA-DE-LA-CARPETA")

    prompt = await _prompt(uc, channel="telegram", chat_id=malicious, ctx=_telegram_ctx(malicious))

    assert "FUERA-DE-LA-CARPETA" not in prompt


# --- S4: {{MEMORY.HOT_FILE}} ---------------------------------------------------------


async def test_hot_file_variable_is_the_path_of_the_user_hot_md(make_uc, agent_dir):
    uc = make_uc(agent_dir, system_prompt=f"Anota en {HOT_VAR}")
    hot = _write(agent_dir / "people" / "alberto" / "hot.md", "HOT-DE-ALBERTO")

    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    assert f"Anota en {hot}" in prompt
    assert Path(str(hot)).is_absolute()
    assert HOT_VAR not in prompt


async def test_hot_file_variable_points_to_a_file_that_does_not_exist_yet(make_uc, agent_dir):
    """El agente lo crea al escribir: la ruta se resuelve igual si el fichero aún no existe."""
    uc = make_uc(agent_dir, system_prompt=HOT_VAR)

    prompt = await _prompt(
        uc, channel="gateway", chat_id="s1", ctx=_gateway_ctx(), identity=ALBERTO
    )

    assert prompt.strip() == str(agent_dir / "people" / "alberto" / "hot.md")


async def test_hot_file_variable_for_a_group(make_uc, agent_dir):
    uc = make_uc(agent_dir, system_prompt=HOT_VAR)

    prompt = await _prompt(
        uc,
        channel="telegram",
        chat_id="-100123",
        ctx=_telegram_ctx("-100123"),
        identity=IdentityScope("telegram", "-100123"),
    )

    assert prompt.strip() == str(agent_dir / "groups" / "telegram" / "-100123" / "hot.md")


async def test_hot_file_variable_stays_literal_without_entity_folder(make_uc, agent_dir):
    cli_uc = make_uc(agent_dir, system_prompt=HOT_VAR)
    sub_uc = make_uc("", system_prompt=HOT_VAR)

    assert (await _prompt(cli_uc, ctx=_cli_ctx())).strip() == HOT_VAR
    assert (
        await _prompt(
            sub_uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
        )
    ).strip() == HOT_VAR


async def test_hot_file_variable_matches_the_file_that_is_read(make_uc, agent_dir):
    uc = make_uc(agent_dir, system_prompt=f"{HOT_VAR}\n---")
    _write(agent_dir / "people" / "alberto" / "hot.md", "CONTENIDO-LEIDO")

    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    path = prompt.split("\n---")[0].strip()
    assert Path(path).read_text(encoding="utf-8") == "CONTENIDO-LEIDO"
    assert "CONTENIDO-LEIDO" in prompt


# --- ~/.inaki/users/ ya no se lee ----------------------------------------------------


async def test_old_users_dir_is_not_read_anymore(uc, agent_dir, tmp_path):
    from inaki.config.home import set_inaki_home

    home = tmp_path / ".inaki"
    _write(home / "users" / "user" / "alberto.md", "VIEJO-USERS")
    _write(home / "users" / "telegram" / "_common.md", "VIEJO-COMUN")
    _write(home / "users" / "telegram" / "42.md", "VIEJO-CHAT")
    set_inaki_home(home)
    try:
        prompt = await _prompt(
            uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
        )
    finally:
        set_inaki_home(None)

    assert "VIEJO" not in prompt


# --- Digest ---------------------------------------------------------------------------


async def test_digest_is_read_from_the_people_folder(uc, agent_dir):
    _write(agent_dir / "people" / "alberto" / "digest.md", "DIGEST-DE-ALBERTO")
    _write(agent_dir / "groups" / "telegram" / "42" / "digest.md", "DIGEST-DE-LA-CONVERSACION")

    prompt = await _prompt(
        uc, channel="telegram", chat_id="42", ctx=_telegram_ctx(), identity=ALBERTO
    )

    assert "DIGEST-DE-ALBERTO" in prompt
    assert "DIGEST-DE-LA-CONVERSACION" not in prompt


async def test_inspect_shows_hot_memory_and_digest_of_the_saved_identity(
    uc, agent_dir, mock_history
):
    mock_history.load_identity.return_value = ALBERTO
    _write(agent_dir / "people" / "alberto" / "digest.md", "DIGEST-DE-ALBERTO")

    result = await uc.inspect("hola", channel="telegram", chat_id="42")

    assert result.memory_digest == "DIGEST-DE-ALBERTO"
