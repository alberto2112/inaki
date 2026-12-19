"""``inaki backup export`` with a selection and with the sensitive tier, end to end.

The scratch home (isolated by the autouse fixture) has two main agents, ``bot`` and
``dev``, sharing every database with the REAL schemas: history with attachment lines,
memories with their vec0 index, identity, scheduler and faces. Each agent's rows carry a
distinctive marker, so "dev's data is not in the ZIP" is checked on the raw bytes, not
only through queries.
"""

from __future__ import annotations

import json
import os
import sqlite3
import zipfile
from pathlib import Path

import pytest
import sqlite_vec
from typer.testing import CliRunner

from inaki.backup.vault import open_vault
from inaki.cli import app
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as IDENTITY_SCHEMA
from inaki.memory.adapters.sqlite_history_store import _CREATE_IDENTITY_TABLE, _CREATE_TABLE
from inaki.memory.adapters.sqlite_memory_repo import _CREATE_EMBEDDINGS, _CREATE_MEMORIES
from inaki.scheduler.adapters.sqlite_repo import _CREATE_LOGS_TABLE, _CREATE_TASKS_TABLE

BOT = "BOT-MARK"
DEV = "DEV-MARK"
GROQ_KEY = "gsk-SELECTIVESECRET"
FERNET = "FERNET-SELECTIVE"
TOKEN = "TOKEN-SELECTIVE"
PASSWORD = "correct horse battery"


def _vec(value: float) -> bytes:
    return sqlite_vec.serialize_float32([value] * 384)


def _agent(home: Path, kind: str, agent_id: str, config: str = "") -> Path:
    folder = home / "agents" / kind / agent_id
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {agent_id}\ndescription: t\n---\nHola.\n")
    if config:
        (folder / "config.yaml").write_text(config)
    return folder


def _build(home: Path, tmp: Path) -> Path:
    ws = (tmp / "ws").resolve()
    for rel in (
        "telegram/bot.jpg",
        "telegram/dev.jpg",
        "gateway/efimeras/e1/x.jpg",
        "dwss/abcd1234/out.txt",
        "free.txt",
    ):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(f"file {rel}")
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "global.yaml").write_text(
        f"providers:\n  groq:\n    api_key: {GROQ_KEY}\nworkspace:\n  path: {ws}\n"
    )
    (home / "secret.key").write_text(FERNET)
    bot = _agent(home, "main", "bot", "delegation:\n  enabled: true\n")
    (bot / "people" / "ana").mkdir(parents=True)
    (bot / "people" / "ana" / "hot.md").write_text(f"{BOT} le gusta el té")
    _agent(home, "main", "dev")
    _agent(home, "sub", "helper")

    data = home / "data"
    data.mkdir(exist_ok=True)
    conn = sqlite3.connect(data / "history.db")
    conn.executescript(_CREATE_TABLE + ";" + _CREATE_IDENTITY_TABLE)
    rows = [
        ("bot", f"{BOT} mirá\n@photo at {ws}/telegram/bot.jpg\n@caption: hola"),
        ("bot", "@photo at /etc/hosts"),  # outside the workspace: never packed
        ("bot", f"@photo at {ws}/telegram/gone.jpg"),  # deleted since
        ("bot", f"@file x (text/plain) at {ws}/gateway/efimeras/e1/x.jpg"),
        ("dev", f"{DEV} @photo\n@photo at {ws}/telegram/dev.jpg"),
    ]
    for agent, content in rows:
        conn.execute(
            "INSERT INTO history (agent_id, role, content, created_at) VALUES (?, 'user', ?, 't')",
            (agent, content),
        )
    conn.execute("INSERT INTO conversation_identity VALUES ('bot', 'telegram', '1', 'user', 'ana')")
    conn.execute(
        "INSERT INTO conversation_identity VALUES ('dev', 'telegram', '2', 'user', 'luis')"
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(data / "inaki.db")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.executescript(_CREATE_MEMORIES + ";" + _CREATE_EMBEDDINGS)
    for mem_id, agent, marker, vec in (("m-bot", "bot", BOT, 0.25), ("m-dev", "dev", DEV, 0.75)):
        conn.execute(
            "INSERT INTO memories (id, content, relevance, tags, created_at, agent_id) "
            "VALUES (?, ?, 1, '[]', 't', ?)",
            (mem_id, marker, agent),
        )
        conn.execute(
            "INSERT INTO memory_embeddings (id, embedding) VALUES (?, ?)", (mem_id, _vec(vec))
        )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(data / "identity.db")
    conn.executescript(IDENTITY_SCHEMA)
    conn.execute("INSERT INTO usuarios VALUES ('ana', 'Ana', 'operator', NULL, 't', NULL)")
    conn.execute(f"INSERT INTO usuarios VALUES ('luis', '{DEV}', 'guest', '[\"dev\"]', 't', NULL)")
    conn.execute(
        f"INSERT INTO tokens VALUES ('{TOKEN}', 'ana', 'invitacion', 't', 't', NULL, NULL)"
    )
    conn.execute("INSERT INTO vinculos VALUES ('telegram', '1', 'ana', '', 't', NULL)")
    conn.execute("INSERT INTO vinculos VALUES ('telegram', '2', 'luis', '', 't', NULL)")
    conn.commit()
    conn.close()

    conn = sqlite3.connect(home / "scheduler.db")
    conn.executescript(_CREATE_TASKS_TABLE + ";" + _CREATE_LOGS_TABLE)
    tasks = [
        (100, {"agent_id": "bot", "task": BOT}, "bot"),
        (101, {"agent_id": "dev", "task": DEV}, "dev"),
        (102, {"agent_id": "dev", "task": DEV}, "bot"),  # bot made it, dev runs it
    ]
    for task_id, payload, creator in tasks:
        conn.execute(
            "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, trigger_payload, "
            "schedule, created_at, created_by) VALUES (?, 't', 'recurrent', 'agent_send', ?, "
            "'* * * * *', 't', ?)",
            (task_id, json.dumps(payload), creator),
        )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(data / "faces.db")
    conn.execute("CREATE TABLE persons (id TEXT PRIMARY KEY, name TEXT)")
    conn.execute(f"INSERT INTO persons VALUES ('p1', '{DEV}')")
    conn.commit()
    conn.close()
    return ws


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = Path(os.environ["INAKI_HOME"])
    _build(home, tmp_path)
    scheduler_cfg = home / "config" / "global.yaml"
    scheduler_cfg.write_text(
        scheduler_cfg.read_text() + f"scheduler:\n  db_filename: {home / 'scheduler.db'}\n"
    )
    return home


def _run(*args: str, stdin: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["backup", "export", *args], input=stdin)
    return result.exit_code, result.output


def _export(*args: str, stdin: str | None = None) -> tuple[dict[str, bytes], str]:
    code, out = _run(*args, stdin=stdin)
    assert code == 0, out
    line = next(line for line in out.splitlines() if line.startswith("Copia creada: "))
    with zipfile.ZipFile(line.removeprefix("Copia creada: ")) as zf:
        return {name: zf.read(name) for name in zf.namelist()}, out


def _db(contents: dict[str, bytes], name: str, tmp: Path) -> sqlite3.Connection:
    path = tmp / name.replace("/", "_")
    path.write_bytes(contents[name])
    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    return conn


def test_one_agent_export_carries_only_its_rows_files_and_users(home: Path, tmp_path: Path) -> None:
    contents, out = _export("--agent", "bot")

    names = set(contents)
    assert "agents/main/bot/SOUL.md" in names
    assert not any(n.startswith("agents/main/dev/") for n in names)
    assert "agents/sub/helper/SOUL.md" in names  # sub-agents: all, by default
    # No byte of dev's data anywhere in the package (databases included).
    payload = b"".join(contents.values())
    assert DEV.encode() not in payload
    assert BOT.encode() in payload

    history = _db(contents, "data/history.db", tmp_path)
    assert {r[0] for r in history.execute("SELECT agent_id FROM history")} == {"bot"}
    memories = _db(contents, "data/memories.db", tmp_path)
    assert memories.execute("SELECT id FROM memories").fetchall() == [("m-bot",)]
    knn = memories.execute(
        "SELECT id FROM memory_embeddings WHERE embedding MATCH ? AND k = 5", (_vec(0.75),)
    ).fetchall()
    assert knn == [("m-bot",)]
    identity = _db(contents, "data/identity.db", tmp_path)
    assert identity.execute("SELECT id, agentes FROM usuarios").fetchall() == [("ana", '["bot"]')]
    assert identity.execute("SELECT usuario_id FROM vinculos").fetchall() == [("ana",)]
    scheduler = _db(contents, "data/scheduler.db", tmp_path)
    assert scheduler.execute("SELECT id FROM scheduled_tasks").fetchall() == [(100,)]
    assert "data/faces.db" not in names  # global: not cut, so out of a partial export

    # Workspace ``referenced``: only what bot's kept rows name, never transient folders.
    ws_files = {n for n in names if n.startswith("workspace/")}
    assert ws_files == {"workspace/telegram/bot.jpg"}
    assert "tarea(s) 102: las creó un agente elegido o el CLI, pero no las ejecuta ninguno" in out
    assert "1 fichero(s) que el historial menciona ya no existen" in out

    manifest = json.loads(contents["manifest.json"])
    assert manifest["selection"]["scope"] == "partial"
    assert manifest["selection"]["agents"] == ["bot"]
    assert manifest["selection"]["workspace"] == "referenced"
    assert "faces" not in manifest["selection"]["databases"]
    for entry in manifest["inventory"]:
        assert entry["arcname"] in names


def test_naming_faces_brings_the_whole_global_database(home: Path) -> None:
    contents, _ = _export("--agent", "bot", "--db", "faces", "--db", "history")
    assert {n for n in contents if n.startswith("data/")} == {"data/faces.db", "data/history.db"}


def test_no_agents_leaves_per_agent_databases_out_with_a_note(home: Path) -> None:
    contents, out = _export("--no-agents", "--workspace", "none")
    assert not any(n.startswith("agents/main/") for n in contents)
    assert "data/history.db" not in contents
    assert "history (sin agentes elegidos: no hay filas que exportar)" in out
    assert not any(n.startswith("workspace") for n in contents)


def test_selectors_leave_config_extensions_and_workspace_out(home: Path) -> None:
    contents, _ = _export("--no-config", "--workspace", "none", "--no-sub-agents")
    assert "config/global.yaml" not in contents
    assert not any(n.startswith(("workspace", "agents/sub/")) for n in contents)
    assert "agents/main/dev/SOUL.md" in contents  # no --agent: nothing is cut


def test_full_export_never_packs_transient_workspace_folders(home: Path) -> None:
    contents, _ = _export()
    ws_files = {n for n in contents if n.startswith("workspace/")}
    assert "workspace/free.txt" in ws_files
    assert not any("efimeras" in n or "dwss" in n for n in ws_files)


@pytest.mark.parametrize(
    "args, message",
    [
        (["--agent", "ghost"], "Agente inexistente: ghost (--agent). Los que hay: bot, dev."),
        (["--agent", "helper"], "'helper' es un subagente: elegilo con --sub-agent"),
        (["--sub-agent", "bot"], "'bot' es un agente principal: elegilo con --agent."),
        (["--db", "nope"], "Base de datos inexistente: nope (--db)."),
        (["--ext", "nope"], "Extensión inexistente: nope (--ext). Los que hay: ninguno."),
        (["--agent", "bot", "--no-agents"], "--agent y --no-agents se excluyen."),
        (["--workspace", "some"], "--workspace es all, referenced o none."),
        (["--password-file", "x"], "--password-file solo tiene sentido con --include-sensitive."),
    ],
)
def test_bad_selection_fails_without_writing_a_zip(
    home: Path, args: list[str], message: str
) -> None:
    code, out = _run(*args)
    assert code != 0
    assert message in out
    assert not list((home / "backups").glob("*.zip")) if (home / "backups").is_dir() else True


def test_sensitive_tier_encrypts_what_the_plain_part_leaves_out(home: Path, tmp_path: Path) -> None:
    pw = tmp_path / "pw.txt"
    pw.write_text(PASSWORD + "\n")

    contents, out = _export("--include-sensitive", "--password-file", str(pw), "--yes")

    assert "Datos sensibles cifrados en secrets.enc." in out
    plain = b"".join(v for k, v in contents.items() if k != "secrets.enc")
    for secret in (GROQ_KEY, FERNET, TOKEN, PASSWORD):
        assert secret.encode() not in plain, secret
        assert secret.encode() not in contents["secrets.enc"], secret
    manifest = json.loads(contents["manifest.json"])
    assert manifest["selection"]["sensitive"] is True
    vault_block = manifest["vault"]
    assert vault_block["kdf"] == "scrypt"
    assert "secret.key" in vault_block["entries"]
    omitted = {o["what"] for o in manifest["omitted"]}
    assert "secret.key" not in omitted
    assert not any("token(s) de registro" in what for what in omitted)

    vault = open_vault(contents["secrets.enc"], PASSWORD)
    assert vault["secret.key"] == FERNET.encode()
    secrets = json.loads(vault["config/secrets.json"])
    assert secrets["config/global.yaml"] == {"providers.groq.api_key": GROQ_KEY}
    sensitive_identity = tmp_path / "sid.db"
    sensitive_identity.write_bytes(vault["data/identity.sensitive.db"])
    conn = sqlite3.connect(sensitive_identity)
    assert conn.execute("SELECT sha256 FROM tokens").fetchall() == [(TOKEN,)]


def test_declining_the_warning_exports_without_the_sensitive_tier(
    home: Path, tmp_path: Path
) -> None:
    contents, out = _export("--include-sensitive", stdin="n\n")
    assert "ATENCIÓN: vas a incluir datos sensibles" in out
    assert "Datos sensibles descartados: la copia sale sin ellos." in out
    assert "secrets.enc" not in contents
    assert json.loads(contents["manifest.json"])["selection"]["sensitive"] is False


def test_password_is_asked_twice_and_must_be_long_enough(home: Path) -> None:
    code, out = _run("--include-sensitive", stdin="y\ncorta\ncorta\n")
    assert code == 1
    assert "8" in out  # the minimum length is named
    contents, _ = _export("--include-sensitive", stdin=f"y\n{PASSWORD}\n{PASSWORD}\n")
    assert "secrets.enc" in contents
    assert PASSWORD not in _  # never echoed


# -- regressions found by the review --------------------------------------------------


def _vault(contents: dict[str, bytes]) -> dict[str, bytes]:
    return open_vault(contents["secrets.enc"], PASSWORD)


def _pw(tmp_path: Path) -> str:
    pw = tmp_path / "pw.txt"
    pw.write_text(PASSWORD + "\n")
    return str(pw)


def _set_workspace(home: Path, path: Path) -> None:
    cfg = home / "config" / "global.yaml"
    lines = [
        f"  path: {path}" if line.startswith("  path: ") else line
        for line in cfg.read_text().splitlines()
    ]
    cfg.write_text("\n".join(lines) + "\n")


def _add_history(home: Path, agent: str, content: str) -> None:
    conn = sqlite3.connect(home / "data" / "history.db")
    conn.execute(
        "INSERT INTO history (agent_id, role, content, created_at) VALUES (?, 'user', ?, 't')",
        (agent, content),
    )
    conn.commit()
    conn.close()


def test_left_out_databases_never_reach_the_vault(home: Path, tmp_path: Path) -> None:
    contents, out = _export(
        "--agent", "bot", "--db", "memories", "--include-sensitive",
        "--password-file", _pw(tmp_path), "--yes",
    )  # fmt: skip

    vault = _vault(contents)
    assert set(vault) == {"config/secrets.json", "secret.key"}
    assert DEV.encode() not in b"".join(vault.values())
    manifest = json.loads(contents["manifest.json"])
    omitted = {(o["what"], o["reason"]) for o in manifest["omitted"]}
    assert ("history", "no elegida") in omitted
    assert not any(what.startswith("data/") for what, _ in omitted)


def test_left_out_databases_are_reported_as_not_chosen_without_the_tier(home: Path) -> None:
    contents, _ = _export("--agent", "bot")
    omitted = json.loads(contents["manifest.json"])["omitted"]
    assert {"what": "faces", "reason": "no elegida"} in omitted
    assert not any(o["what"] == "data/faces.db" for o in omitted)


def test_a_cut_vault_keeps_only_the_selected_users_tokens(home: Path, tmp_path: Path) -> None:
    conn = sqlite3.connect(home / "data" / "identity.db")
    conn.execute(
        f"INSERT INTO tokens VALUES ('{DEV}-TOKEN', 'luis', 'invitacion', 't', 't', NULL, NULL)"
    )
    conn.commit()
    conn.close()

    contents, out = _export(
        "--agent", "bot", "--include-sensitive", "--password-file", _pw(tmp_path), "--yes"
    )

    sensitive = tmp_path / "sid.db"
    sensitive.write_bytes(_vault(contents)["data/identity.sensitive.db"])
    assert sqlite3.connect(sensitive).execute("SELECT sha256 FROM tokens").fetchall() == [(TOKEN,)]
    # And the plain manifest does not count what the other agents have.
    assert "token(s) de registro" not in out


def test_shared_caches_stay_out_of_a_cut(home: Path) -> None:
    thumbs = home / "data" / "gateway_thumbs"
    thumbs.mkdir()
    (thumbs / "f-dev.jpg").write_text(DEV)

    contents, out = _export("--agent", "bot", "--include-caches")
    assert not any(n.startswith("data/gateway_thumbs") for n in contents)
    assert "data/gateway_thumbs (caché compartida entre agentes" in out
    full, _ = _export("--include-caches")
    assert "data/gateway_thumbs/f-dev.jpg" in full


def test_full_export_packs_the_sub_agents_own_workspaces(home: Path, tmp_path: Path) -> None:
    own = tmp_path / "helper-ws"
    own.mkdir()
    (own / "notes.txt").write_text("helper")
    (home / "agents" / "sub" / "helper" / "config.yaml").write_text(f"workspace:\n  path: {own}\n")
    contents, _ = _export()
    assert "workspace.helper/notes.txt" in contents


def test_a_left_out_database_inside_the_workspace_is_never_walked(home: Path) -> None:
    _set_workspace(home, home)  # the home is the workspace; scheduler.db sits at its root
    contents, _ = _export("--db", "history")
    assert not any(n.startswith("workspace/") and ".db" in n for n in contents)
    assert "data/scheduler.db" not in contents


def test_a_path_in_another_case_cannot_reach_protected_files(home: Path, tmp_path: Path) -> None:
    probe = tmp_path / "CaseProbe"
    probe.mkdir()
    if not (tmp_path / "caseprobe").exists():
        pytest.skip("case-sensitive filesystem")
    _set_workspace(home, home)
    for rel in ("CONFIG/global.yaml", "Secret.key", "DATA/history.db"):
        _add_history(home, "bot", f"@file x at {home}/{rel}")

    contents, _ = _export("--agent", "bot")

    payload = b"".join(contents.values())
    assert GROQ_KEY.encode() not in payload
    assert FERNET.encode() not in payload
    assert DEV.encode() not in payload
    assert not any(n.startswith("workspace/") for n in contents)


def test_naming_every_main_agent_is_the_full_export(home: Path) -> None:
    named, _ = _export("--agent", "bot", "--agent", "dev")
    full, _ = _export()
    assert set(named) - {"manifest.json"} == set(full) - {"manifest.json"}
    assert json.loads(named["manifest.json"])["selection"]["agents"] == "all"


def test_a_task_created_from_the_cli_left_out_by_a_cut_is_reported(home: Path) -> None:
    conn = sqlite3.connect(home / "scheduler.db")
    conn.execute(
        "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, trigger_payload, "
        "schedule, created_at, created_by) VALUES (103, 't', 'recurrent', 'agent_send', ?, "
        "'* * * * *', 't', '')",
        (json.dumps({"agent_id": "dev", "task": "x"}),),
    )
    conn.commit()
    conn.close()
    _, out = _export("--agent", "bot")
    assert "tarea(s) 102, 103:" in out


def test_faces_with_a_subset_of_agents_carries_a_warning(home: Path) -> None:
    contents, out = _export("--agent", "bot", "--db", "faces")
    assert "faces viaja entera" in out
    assert any("faces viaja entera" in w for w in json.loads(contents["manifest.json"])["warnings"])


def test_no_config_leaves_the_include_targets_out(home: Path) -> None:
    (home / "prompts").mkdir()
    (home / "prompts" / "x.md").write_text("estilo")
    soul = home / "agents" / "main" / "bot" / "SOUL.md"
    soul.write_text(soul.read_text() + "@include(prompts/x.md)\n")

    with_config, _ = _export()
    assert "prompts/x.md" in with_config
    without, _ = _export("--no-config")
    assert "prompts/x.md" not in without


def test_ext_selects_extensions_and_no_ext_leaves_them_out(home: Path) -> None:
    for name in ("alfa", "beta"):
        (home / "ext" / name).mkdir(parents=True)
        (home / "ext" / name / "manifest.py").write_text("")

    some, _ = _export("--ext", "alfa")
    assert "ext/alfa/manifest.py" in some
    assert not any(n.startswith("ext/beta/") for n in some)
    none, _ = _export("--no-ext")
    assert not any(n.startswith("ext/") for n in none)


def test_an_unusable_path_in_a_history_row_does_not_abort_the_export(home: Path) -> None:
    _add_history(home, "bot", "@file notas at /" + "palabra " * 40)
    contents, _ = _export("--agent", "bot")
    assert "workspace/telegram/bot.jpg" in contents
