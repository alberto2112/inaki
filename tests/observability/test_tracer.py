"""``JsonlTurnTracer``: escribe por agente, recorta lo largo y JAMÁS rompe el turno."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from inaki.observability import JsonlTurnTracer


def _events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_writes_one_line_per_event_with_bound_context(tmp_path: Path) -> None:
    tracer = JsonlTurnTracer(tmp_path / "turns")
    turn = tracer.bind(agent_id="asistente", turn_id="abc123", channel="cli")

    turn.trace("turn.start", user_input="hola")
    turn.trace("turn.end", response="chau")

    events = _events(tmp_path / "turns" / "asistente.jsonl")
    assert [e["event"] for e in events] == ["turn.start", "turn.end"]
    assert events[0]["agent_id"] == "asistente"
    assert events[0]["turn_id"] == "abc123"
    assert events[0]["channel"] == "cli"
    assert events[0]["user_input"] == "hola"
    assert "ts" in events[0]


def test_bind_does_not_mutate_parent(tmp_path: Path) -> None:
    parent = JsonlTurnTracer(tmp_path)
    parent.bind(agent_id="a").trace("x")
    parent.bind(agent_id="b").trace("y")

    assert (tmp_path / "a.jsonl").exists() and (tmp_path / "b.jsonl").exists()
    assert not (tmp_path / "sin-agente.jsonl").exists()


def test_truncates_long_strings_also_nested(tmp_path: Path) -> None:
    tracer = JsonlTurnTracer(tmp_path, max_field_chars=10).bind(agent_id="a")

    tracer.trace("turn.prompt", system_prompt="x" * 50, messages=[{"content": "y" * 50}])

    event = _events(tmp_path / "a.jsonl")[0]
    assert event["system_prompt"].startswith("xxxxxxxxxx… [recortado, 50 chars]")
    assert event["messages"][0]["content"].startswith("yyyyyyyyyy… [recortado")


def test_write_failure_does_not_propagate_and_warns_once(tmp_path: Path, caplog) -> None:
    blocked = tmp_path / "fichero"
    blocked.write_text("no soy un directorio")
    tracer = JsonlTurnTracer(blocked / "turns").bind(agent_id="a")

    with caplog.at_level(logging.WARNING):
        tracer.trace("turn.start")
        tracer.trace("turn.end")

    warnings = [r for r in caplog.records if "Traza de turno deshabilitada" in r.getMessage()]
    assert len(warnings) == 1
