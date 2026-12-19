"""``inaki backup inspect`` over a scratch home (the autouse fixture isolates it).

Two main agents share ``history.db`` and the memories file, one delegates to a sub-agent and
names a memory job's sub-agent, one has a ``people/`` folder. The catalog must count rows per
agent from the real schemas and suggest each dependency with its reason.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from inaki.cli import app
from inaki.memory.adapters.sqlite_history_store import _CREATE_IDENTITY_TABLE, _CREATE_TABLE
from inaki.memory.adapters.sqlite_memory_repo import _CREATE_MEMORIES


def _agent(home: Path, kind: str, agent_id: str, config: str = "") -> Path:
    folder = home / "agents" / kind / agent_id
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {agent_id}\ndescription: t\n---\nHola.\n")
    if config:
        (folder / "config.yaml").write_text(config)
    return folder


def _build_home(home: Path, tmp: Path) -> None:
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "global.yaml").write_text(f"workspace:\n  path: {tmp / 'ws'}\n")
    (tmp / "ws").mkdir()
    (tmp / "ws" / "a.txt").write_text("12345")
    bot = _agent(
        home,
        "main",
        "bot",
        "delegation:\n  enabled: true\n  allowed_targets: [helper, ghost]\n"
        "memories:\n  consolidation:\n    agent_id: extractor\n",
    )
    (bot / "people" / "ana").mkdir(parents=True)
    (bot / "people" / "ana" / "hot.md").write_text("le gusta el té")
    _agent(home, "main", "dev")
    _agent(home, "sub", "helper")
    _agent(home, "sub", "extractor")
    _agent(home, "sub", "unused")

    data = home / "data"
    data.mkdir(exist_ok=True)
    conn = sqlite3.connect(data / "history.db")
    conn.executescript(_CREATE_TABLE + ";" + _CREATE_IDENTITY_TABLE)
    for agent, n in (("bot", 3), ("dev", 1)):
        for i in range(n):
            conn.execute(
                "INSERT INTO history (agent_id, role, content, created_at) VALUES (?, 'user', ?, 't')",
                (agent, f"m{i}"),
            )
    conn.execute(
        "INSERT INTO conversation_identity VALUES ('dev', 'telegram', '7', 'user', 'luis')"
    )
    conn.commit()
    conn.close()
    conn = sqlite3.connect(data / "inaki.db")
    conn.executescript(_CREATE_MEMORIES)
    rows: list[tuple[str, str | None, int]] = [
        ("m1", "bot", 0),
        ("m2", "bot", 0),
        ("m3", "bot", 1),
        ("m4", "dev", 0),
        ("m5", None, 0),
    ]
    for mem_id, owner, deleted in rows:
        conn.execute(
            "INSERT INTO memories (id, content, relevance, tags, created_at, agent_id, deleted) "
            "VALUES (?, 'x', 1, '[]', 't', ?, ?)",
            (mem_id, owner, deleted),
        )
    conn.commit()
    conn.close()


def _home(tmp: Path) -> Path:
    home = Path(os.environ["INAKI_HOME"])
    _build_home(home, tmp)
    return home


def _inspect(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["backup", "inspect", *args])
    return result.exit_code, result.output


def test_inspect_json_counts_rows_per_agent_and_suggests_dependencies(tmp_path: Path) -> None:
    _home(tmp_path)

    code, out = _inspect("--json")

    assert code == 0, out
    catalog = json.loads(out)
    agents = {a["id"]: a for a in catalog["agents"]}
    assert set(agents) == {"bot", "dev"}
    # Soft-deleted and agentless memories are not counted: they never travel when cutting.
    assert agents["bot"]["counts"] == {"history": 3, "memories": 2}
    assert agents["dev"]["counts"] == {"history": 1, "memories": 1}
    bot = {(s["category"], s["id"]): s["reason"] for s in agents["bot"]["suggests"]}
    assert bot == {
        ("sub_agent", "helper"): "delegation.allowed_targets",
        ("sub_agent", "extractor"): "memories.consolidation.agent_id",
        ("database", "identity"): "nombra usuarios (people/<usuario> o cli.user)",
    }
    dev = {(s["category"], s["id"]) for s in agents["dev"]["suggests"]}
    assert dev == {("database", "identity")}
    assert {s["id"] for s in catalog["sub_agents"]} == {"helper", "extractor", "unused"}
    kinds = {d["id"] for d in catalog["databases"]}
    assert {"history", "memories"} <= kinds
    assert all(d["size"] > 0 for d in catalog["databases"])
    assert [w["id"] for w in catalog["workspaces"]] == ["workspace"]
    assert catalog["workspaces"][0]["size"] == 5
    assert catalog["config_size"] > 0


def test_inspect_text_lists_every_section(tmp_path: Path) -> None:
    _home(tmp_path)

    code, out = _inspect()

    assert code == 0, out
    for title in ("Agentes:", "Subagentes:", "Bases de datos:", "Extensiones:", "Workspaces:"):
        assert title in out
    assert "sugiere sub_agent 'helper': delegation.allowed_targets" in out
    assert "(history: 3, memories: 2)" in out


def test_inspect_does_not_write_the_instance(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _inspect()  # first run may render missing defaults, as every command does
    before = {p: p.stat().st_mtime_ns for p in home.rglob("*") if p.is_file()}

    code, _ = _inspect("--json")

    assert code == 0
    after = {p: p.stat().st_mtime_ns for p in home.rglob("*") if p.is_file()}
    assert after == before


def test_inspect_survives_an_unreadable_agent_folder(tmp_path: Path) -> None:
    home = _home(tmp_path)
    people = home / "agents" / "main" / "bot" / "people"
    people.mkdir(parents=True, exist_ok=True)
    people.chmod(0)
    try:
        code, out = _inspect("--json")
    finally:
        people.chmod(0o700)

    assert code == 0, out
    catalog = json.loads(out)
    assert {a["id"] for a in catalog["agents"]} == {"bot", "dev"}
    assert any(str(people) in w for w in catalog["warnings"])
