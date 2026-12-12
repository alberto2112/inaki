"""Camino dorado 1: del YAML en disco a un turno persistido.

Protege el contrato que las fases 2 (config), 7 (memory/tools) y 9 (app) van a
reescribir por dentro: "dado un home con ``global.yaml`` + ``agents/main/x/``, el
composition root construye un agente que responde y deja rastro en ``history.db``,
y el ciclo de vida arranca y se apaga sin error".
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from inaki.shared.channel_context import ChannelContext

from .conftest import AGENT_ID, LLM_RESPONSE, USER_ID, FakeLLM


def _history_rows(home: Path) -> list[tuple[str, str, str, str]]:
    with sqlite3.connect(home / "data" / "history.db") as conn:
        return conn.execute(
            "SELECT role, content, channel, chat_id FROM history ORDER BY id"
        ).fetchall()


async def test_yaml_to_persisted_turn(home: Path, app_container, external_edges: FakeLLM):
    agent = app_container.get_agent(AGENT_ID)
    ctx = ChannelContext(channel_type="cli", user_id=USER_ID, chat_id=USER_ID)

    response = await agent.run_agent.execute("hola, ¿quién sos?", ctx=ctx)

    assert response == LLM_RESPONSE
    assert len(external_edges.calls) == 1
    assert "asistente de prueba" in external_edges.calls[0]["system_prompt"]

    rows = _history_rows(home)
    assert [(role, channel, chat) for role, _, channel, chat in rows] == [
        ("user", "cli", USER_ID),
        ("assistant", "cli", USER_ID),
    ]
    assert rows[0][1] == "hola, ¿quién sos?"
    assert rows[1][1] == LLM_RESPONSE


async def test_lifecycle_starts_and_stops(home: Path, app_container):
    await app_container.startup()
    try:
        assert (home / "data" / "scheduler.db").exists()
    finally:
        await app_container.shutdown()


def test_runtime_paths_anchor_to_home(home: Path, app_container):
    """El home relocaliza TODO: ningún path efectivo escapa de ``tmp_path``."""
    cfg = app_container.get_agent(AGENT_ID).agent_config
    for path in (
        cfg.chat_history.db_filename,
        cfg.memories.db_filename,
        cfg.embedding.cache_filename,
        app_container.global_config.scheduler.db_filename,
    ):
        assert Path(path).is_relative_to(home), path


async def test_debug_mode_leaves_turn_trace(
    home: Path, config_files, external_edges: FakeLLM, monkeypatch
):
    """``--debug`` (override de proceso) → el mismo arranque deja ``debug/turns/<agent>.jsonl``."""
    import json

    from inaki.config import AgentRegistry, ensure_user_config, load_global_config
    from inaki.observability import set_debug_override
    from inaki.app.assembly import assemble

    set_debug_override(True)
    try:
        config_dir, agents_dir = config_files
        ensure_user_config(config_dir, agents_dir)
        global_config, global_raw = load_global_config(config_dir)
        container = assemble(
            global_config, AgentRegistry(agents_dir, global_raw), config_dir=config_dir
        )
        ctx = ChannelContext(channel_type="cli", user_id=USER_ID, chat_id=USER_ID)

        await container.get_agent(AGENT_ID).run_agent.execute("probando debug", ctx=ctx)
    finally:
        set_debug_override(None)

    trace = home / "debug" / "turns" / f"{AGENT_ID}.jsonl"
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in events] == [
        "turn.start",
        "turn.routing",
        "turn.prompt",
        "llm.response",
        "turn.end",
    ]
    assert {e["turn_id"] for e in events} == {events[0]["turn_id"]}
    assert events[0]["user_input"] == "probando debug"
    assert "asistente de prueba" in events[2]["system_prompt"]
    assert events[-1]["response"] == LLM_RESPONSE


def test_without_debug_there_is_no_traces_dir(home: Path, app_container, external_edges):
    assert not (home / "debug").exists()
