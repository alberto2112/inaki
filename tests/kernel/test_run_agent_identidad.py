"""``RunAgentUseCase.execute(identidad=)``: guardar/leer la identidad y digest/users por identidad.

Cubre 1.4.1 (resolver y guardar la identidad del turno) y 1.4.2 (digest y ``users/``
según la identidad; C-2: solo el canal reservado ``user`` cambia la clave del fichero).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.channel_context import ChannelContext, TurnScope, current_turn_scope
from inaki.shared.identity import IdentityScope


@pytest.fixture
def raiz(tmp_path):
    """Home de instancia en un tmp con ``users/`` y ``mem/``. Devuelve el home."""
    from inaki.config.home import set_inaki_home

    home = tmp_path / ".inaki"
    (home / "users").mkdir(parents=True)
    (home / "mem").mkdir()
    set_inaki_home(home)
    yield home
    set_inaki_home(None)


@pytest.fixture
def uc(
    raiz, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    settings = build_run_agent_settings(agent_config)
    memoria = settings.memory.model_copy(
        update={"digest_template": str(raiz / "mem" / "digest_{agent_id}_{channel}_{chat_id}.md")}
    )
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=settings.model_copy(update={"memory": memoria}),
    )


async def _correr(uc: RunAgentUseCase, **kwargs) -> tuple[TurnScope | None, dict]:
    """Ejecuta un turno y devuelve el scope visto por el tool loop y sus kwargs."""
    visto: list[tuple[TurnScope | None, dict]] = []

    async def loop_espia(*_args, **kw) -> str:
        visto.append((current_turn_scope(), kw))
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=loop_espia):
        await uc.execute("hola", **kwargs)
    assert len(visto) == 1
    return visto[0]


def _escribir(ruta, texto: str) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(texto, encoding="utf-8")


async def _prompt_del_turno(uc: RunAgentUseCase, **kwargs) -> str:
    _, kw = await _correr(uc, **kwargs)
    return kw["system_prompt"]


# --- 1.4.1 -----------------------------------------------------------------


async def test_execute_con_identidad_la_guarda(uc, mock_history):
    identidad = IdentityScope("user", "alberto")

    scope, _ = await _correr(uc, channel="telegram", chat_id="42", identidad=identidad)

    mock_history.save_identity.assert_awaited_once_with(
        uc._settings.agent_id, IdentityScope("telegram", "42"), identidad
    )
    mock_history.load_identity.assert_not_awaited()
    assert scope == TurnScope("telegram", "42", identidad)


async def test_execute_sin_identidad_lee_la_guardada(uc, mock_history):
    """Scheduler / ``[bg-N]``: sin identidad explícita, la conversación ya tiene una."""
    guardada = IdentityScope("user", "alberto")
    mock_history.load_identity.return_value = guardada

    scope, _ = await _correr(uc, channel="telegram", chat_id="42")

    mock_history.load_identity.assert_awaited_once_with(uc._settings.agent_id, "telegram", "42")
    mock_history.save_identity.assert_not_awaited()
    assert scope is not None and scope.identidad == guardada


async def test_execute_sin_nada_usa_conversacion(uc, mock_history):
    scope, _ = await _correr(uc, channel="telegram", chat_id="42")

    mock_history.save_identity.assert_not_awaited()
    assert scope == TurnScope("telegram", "42")
    assert scope.identidad is None
    assert scope.clave_de_identidad == IdentityScope("telegram", "42")


# --- 1.4.2 -----------------------------------------------------------------


async def test_digest_usa_identidad(uc, raiz):
    _escribir(raiz / "mem" / "digest_test_user_alberto.md", "DIGEST-DEL-USUARIO")
    _escribir(raiz / "mem" / "digest_test_telegram_42.md", "DIGEST-DE-LA-CONVERSACION")

    prompt = await _prompt_del_turno(
        uc, channel="telegram", chat_id="42", identidad=IdentityScope("user", "alberto")
    )

    assert "DIGEST-DEL-USUARIO" in prompt
    assert "DIGEST-DE-LA-CONVERSACION" not in prompt


async def test_digest_sin_identidad_es_el_de_la_conversacion(uc, raiz):
    _escribir(raiz / "mem" / "digest_test_telegram_42.md", "DIGEST-DE-LA-CONVERSACION")

    prompt = await _prompt_del_turno(uc, channel="telegram", chat_id="42")

    assert "DIGEST-DE-LA-CONVERSACION" in prompt


async def test_users_dir_canal_user(uc, raiz):
    _escribir(raiz / "users" / "user" / "alberto.md", "CTX-USUARIO")
    _escribir(raiz / "users" / "telegram" / "42.md", "CTX-CHAT")
    ctx = ChannelContext(channel_type="telegram", user_id="9", chat_id="42")

    texto = uc._read_user_context(ctx, IdentityScope("user", "alberto"))

    assert texto == "CTX-USUARIO"


async def test_contextid_es_el_slug_con_canal_user(uc, raiz):
    uc._settings = uc._settings.model_copy(update={"system_prompt": "ctx={{CHANNEL.CONTEXTID}}"})
    ctx = ChannelContext(channel_type="telegram", user_id="9", chat_id="42")

    prompt = await _prompt_del_turno(uc, ctx=ctx, identidad=IdentityScope("user", "alberto"))

    assert "ctx=alberto" in prompt


async def test_cli_sin_cambios_contexid_es_user_id(uc, raiz):
    """C-2: sin identidad ``user`` el fichero sigue siendo ``users/cli/<user>.md``."""
    _escribir(raiz / "users" / "cli" / "local.md", "CTX-CLI")
    uc._settings = uc._settings.model_copy(update={"system_prompt": "ctx={{CHANNEL.CONTEXTID}}"})
    ctx = ChannelContext(channel_type="cli", user_id="local")

    assert uc._read_user_context(ctx) == "CTX-CLI"
    assert uc._read_user_context(ctx, IdentityScope("cli", "local")) == "CTX-CLI"
    prompt = await _prompt_del_turno(uc, ctx=ctx)
    assert "ctx=local" in prompt
    assert "CTX-CLI" in prompt


async def test_common_md_del_canal_de_la_conversacion(uc, raiz):
    _escribir(raiz / "users" / "telegram" / "_common.md", "COMUN-TELEGRAM")
    _escribir(raiz / "users" / "user" / "_common.md", "COMUN-USER")
    _escribir(raiz / "users" / "user" / "alberto.md", "CTX-USUARIO")
    ctx = ChannelContext(channel_type="telegram", user_id="9", chat_id="42")

    texto = uc._read_user_context(ctx, IdentityScope("user", "alberto"))

    assert texto == "COMUN-TELEGRAM\n\nCTX-USUARIO"


async def test_inspect_lee_el_digest_de_la_identidad_guardada(uc, raiz, mock_history):
    """``inspect`` muestra lo que vería el turno: digest por la identidad guardada."""
    mock_history.load_identity.return_value = IdentityScope("user", "alberto")
    _escribir(raiz / "mem" / "digest_test_user_alberto.md", "DIGEST-DEL-USUARIO")
    _escribir(raiz / "mem" / "digest_test_telegram_42.md", "DIGEST-DE-LA-CONVERSACION")

    resultado = await uc.inspect("hola", channel="telegram", chat_id="42")

    assert resultado.memory_digest == "DIGEST-DEL-USUARIO"
    mock_history.save_identity.assert_not_awaited()


async def test_fallo_al_resolver_identidad_no_filtra_el_contexto(uc, mock_history):
    """Si ``history.db`` falla al resolver la identidad, el ContextVar del canal se
    restaura igual (judgment-day PR1, W1)."""
    from inaki.shared.channel_context import current_channel_context

    mock_history.load_identity.side_effect = RuntimeError("database is locked")
    ctx = ChannelContext(channel_type="telegram", user_id="7", chat_id="42")

    with pytest.raises(RuntimeError):
        await uc.execute("hola", ctx=ctx)

    assert current_channel_context() is None
    assert current_turn_scope() is None
