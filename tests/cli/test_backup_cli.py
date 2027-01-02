"""``inaki backup export`` end to end over a scratch home (the autouse fixture isolates it).

The home has a bit of everything a real one has: credentials in two YAML layers,
``@include`` lines (legitimate ones and ones aimed at the instance's keys), workspaces,
every kind of database (one in WAL with tokens, devices and credential-carrying tasks),
an agent with its own database and workspace, caches, extension state in ``data/``, legacy
leftovers, junk, a symlink and an unreadable file. The export must pack what travels and
nothing else.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import sqlite3
import stat
import zipfile
from pathlib import Path

import pytest
import sqlite_vec
from typer.testing import CliRunner

from inaki.backup.domain import FORMAT_VERSION
from inaki.backup.lock import backup_lock
from inaki.channels.gateway.sessions import _SCHEMA as GATEWAY_SESSIONS_SCHEMA
from inaki.channels.gateway.store import _CREATE_DEVICES
from inaki.cli import app
from inaki.identity.adapters.sqlite_identity_store import _SCHEMA as IDENTITY_SCHEMA
from inaki.scheduler.adapters.sqlite_repo import _CREATE_LOGS_TABLE, _CREATE_TASKS_TABLE

SECRETS = (
    "gsk-REALSECRET",
    "123:TGSECRET",
    "TOKENHASH",
    "DEVICEHASH",
    "curl-SECRET",
    "URLSECRET",
    "FERNETKEY",
    "TOOLCFG",
    "TLSKEY",
    "COOKIE",
)


def _db(path: Path, *statements: str, script: str | None = None, wal: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    if script:
        conn.executescript(script)
    for statement in statements:
        conn.execute(statement)
    conn.commit()
    conn.close()


def _task(task_id: int, trigger: str, payload: str) -> str:
    return (
        "INSERT INTO scheduled_tasks (id, name, task_kind, trigger_type, trigger_payload, "
        f"schedule, created_at) VALUES ({task_id}, 't{task_id}', 'recurrent', '{trigger}', "
        f"'{payload}', '* * * * *', 't')"
    )


def _global_yaml(home: Path, workspace: Path, notes: Path) -> None:
    (home / "config" / "global.yaml").write_text(
        "# mine\n"
        "providers:\n  groq:\n    api_key: gsk-REALSECRET\n"
        f"workspace:\n  path: {workspace}\n"
        f"knowledge:\n  sources:\n    - id: notes\n      type: document\n      path: {notes}\n"
    )


def _build_home(home: Path, tmp: Path, workspace: Path | None = None) -> Path:
    workspace = workspace or tmp / "ws"
    (workspace / "telegram").mkdir(parents=True, exist_ok=True)
    (workspace / "telegram" / "a.jpg").write_bytes(b"jpg")
    (workspace / "notes.bak").write_text("junk")
    (tmp / "outside.txt").write_text("outside")
    (workspace / "link.txt").symlink_to(tmp / "outside.txt")
    locked = workspace / "locked.txt"
    locked.write_text("private")
    locked.chmod(0)
    (tmp / "ws_iso").mkdir()
    (tmp / "ws_iso" / "iso.txt").write_text("iso")
    (tmp / "notes").mkdir()
    (tmp / "notes" / "n.md").write_text("doc")

    (home / "config").mkdir(parents=True)
    _global_yaml(home, workspace, tmp / "notes")
    (home / "config" / "tool_config.yaml").write_text("x: enc:TOOLCFG\n")
    (home / "secret.key").write_text("FERNETKEY")

    bot = home / "agents" / "main" / "bot"
    bot.mkdir(parents=True)
    (bot / "SOUL.md").write_text(
        "---\nname: Bot\ndescription: t\n---\nHola.\n"
        "@include(prompts/x.md)\n"
        "@include(secret.key)\n"
        "@include(config/tool_config.yaml)\n"
        "@include(config/global.yaml)\n"
        "@include(data/myext_session.json)\n"
        f"@include({tmp / 'outside.txt'})\n"
        f"@include({workspace / 'telegram' / 'a.jpg'})\n"
    )
    (bot / "config.yaml").write_text('channels:\n  telegram:\n    token: "123:TGSECRET"\n')
    (bot / "people" / "ana").mkdir(parents=True)
    # The LLM writes hot.md: an include aimed at the key must not smuggle it out.
    (bot / "people" / "ana" / "hot.md").write_bytes(
        b"le gusta el t\xe9\n@include(secret.key)\n@include(prompts/hot.md)\n"
    )
    (bot / "people" / "ana" / "digest.md").write_text("@include(prompts/never.md)\n")
    (bot / "config.yaml.bak").write_text("old")
    iso = home / "agents" / "main" / "iso"
    iso.mkdir(parents=True)
    (iso / "SOUL.md").write_text("---\nname: Iso\ndescription: t\n---\nAislado.\n")
    (iso / "config.yaml").write_text(
        f"chat_history:\n  db_filename: iso.db\nworkspace:\n  path: {tmp / 'ws_iso'}\n"
    )
    helper = home / "agents" / "sub" / "helper"
    helper.mkdir(parents=True)
    (helper / "SOUL.md").write_text("---\nname: H\ndescription: ayuda\n---\nAyudo.\n")
    (home / "agents" / "inaki.yaml.bak").write_text("legacy")
    (home / "prompts").mkdir()
    (home / "prompts" / "x.md").write_text("included")
    (home / "prompts" / "hot.md").write_text("from hot")
    (home / "prompts" / "never.md").write_text("never expanded")
    (home / "users").mkdir()
    (home / "debug" / "turns").mkdir(parents=True)
    (home / "debug" / "turns" / "t.json").write_text("{}")
    (home / "ext" / "myext").mkdir(parents=True)
    (home / "ext" / "myext" / "manifest.py").write_text("TOOLS = []\n")
    (home / "ext" / "myext" / "__pycache__").mkdir()
    (home / "ext" / "myext" / "__pycache__" / "m.pyc").write_bytes(b"x")
    (home / "knowledge").mkdir()
    _db(home / "knowledge" / "notes.db", "CREATE TABLE chunks (t TEXT)")
    (home / "models" / "e5-small").mkdir(parents=True)
    (home / "models" / "e5-small" / "model.onnx").write_bytes(b"onnx")

    data = home / "data"
    data.mkdir()
    for name in ("history.db", "iso.db"):
        _db(
            data / name,
            "CREATE TABLE history (id INTEGER PRIMARY KEY, agent_id TEXT, content TEXT)",
            "INSERT INTO history (agent_id, content) VALUES ('bot', 'hola')",
        )
    conn = sqlite3.connect(data / "inaki.db")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, agent_id TEXT)")
    conn.execute("CREATE VIRTUAL TABLE memory_embeddings USING vec0(embedding FLOAT[4])")
    conn.execute("INSERT INTO memories VALUES ('m1', 'bot')")
    conn.commit()
    conn.close()
    _db(
        data / "identity.db",
        "INSERT INTO usuarios VALUES ('ana', 'Ana', 'operator', NULL, 't', NULL)",
        "INSERT INTO tokens VALUES ('TOKENHASH', 'ana', 'invitacion', 't', 't', NULL, NULL)",
        script=IDENTITY_SCHEMA,
        wal=True,
    )
    _db(
        data / "scheduler.db",
        _CREATE_TASKS_TABLE,
        _CREATE_LOGS_TABLE,
        _task(100, "agent_send", "{}"),
        _task(101, "shell_exec", '{"command": "curl-SECRET"}'),
        _task(102, "webhook", '{"url": "https://api.telegram.org/botURLSECRET/sendMessage"}'),
    )
    _db(
        data / "gateway.db",
        *GATEWAY_SESSIONS_SCHEMA,
        _CREATE_DEVICES,
        "INSERT INTO dispositivos VALUES ('d', 'phone', 'DEVICEHASH', 't', NULL)",
        "INSERT INTO sesiones VALUES ('s1', 'ana', 'bot', 'persistente', NULL, 't', 't')",
    )
    _db(data / "faces.db", "CREATE TABLE persons (id TEXT)")
    _db(data / "telegram_files.db", "CREATE TABLE files (id TEXT)")
    _db(data / "background_tasks.db", "CREATE TABLE bg_tasks (id INTEGER)", wal=True)
    _db(data / "embedding_cache.db", "CREATE TABLE embedding_cache (k TEXT)")
    (data / "gateway_tls").mkdir()
    (data / "gateway_tls" / "key.pem").write_text("TLSKEY")
    (data / "gateway_thumbs").mkdir()
    (data / "gateway_thumbs" / "t.jpg").write_bytes(b"thumb")
    (data / "myext_session.json").write_text('{"cookie": "COOKIE"}')
    return home


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return _build_home(Path(os.environ["INAKI_HOME"]), tmp_path)


def _run(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["backup", "export", *args])
    return result.exit_code, result.output


def _export(*args: str) -> Path:
    code, output = _run(*args)
    assert code == 0, output
    line = next(line for line in output.splitlines() if line.startswith("Copia creada: "))
    return Path(line.removeprefix("Copia creada: "))


def _contents(zip_path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(zip_path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _assert_no_secrets(contents: dict[str, bytes]) -> None:
    payload = b"".join(contents.values())
    for secret in SECRETS:
        assert secret.encode() not in payload, secret


def test_full_export_packs_what_travels_and_nothing_else(home: Path, tmp_path: Path) -> None:
    zip_path = _export()

    assert zip_path.parent == home / "backups"
    assert stat.S_IMODE(zip_path.stat().st_mode) == 0o600
    assert stat.S_IMODE((home / "backups").stat().st_mode) == 0o700
    contents = _contents(zip_path)
    assert set(contents) == {
        "manifest.json",
        "config/global.yaml",
        "agents/main/bot/SOUL.md",
        "agents/main/bot/config.yaml",
        "agents/main/bot/people/ana/hot.md",
        "agents/main/bot/people/ana/digest.md",
        "agents/main/iso/SOUL.md",
        "agents/main/iso/config.yaml",
        "agents/sub/helper/SOUL.md",
        "prompts/x.md",
        "prompts/hot.md",
        "ext/myext/manifest.py",
        "workspace/telegram/a.jpg",
        "workspace.iso/iso.txt",
        "data/history.db",
        "data/history.iso.db",
        "data/memories.db",
        "data/identity.db",
        "data/scheduler.db",
        "data/gateway.db",
        "data/faces.db",
        "data/telegram_files.db",
    }
    _assert_no_secrets(contents)

    for name in ("identity", "scheduler", "gateway"):
        (tmp_path / f"{name}.db").write_bytes(contents[f"data/{name}.db"])
    check = tmp_path
    assert sqlite3.connect(check / "identity.db").execute("SELECT id FROM usuarios").fetchall() == [
        ("ana",)
    ]
    assert sqlite3.connect(check / "scheduler.db").execute(
        "SELECT id FROM scheduled_tasks"
    ).fetchall() == [(100,)]
    assert sqlite3.connect(check / "gateway.db").execute(
        "SELECT session_id FROM sesiones"
    ).fetchall() == [("s1",)]

    manifest = json.loads(contents["manifest.json"])
    assert manifest["format_version"] == FORMAT_VERSION
    assert manifest["selection"] == {
        "scope": "full",
        "agents": "all",
        "sub_agents": "all",
        "config": True,
        "databases": [
            "faces",
            "gateway",
            "history",
            "identity",
            "memories",
            "scheduler",
            "telegram_files",
        ],
        "workspace": "all",
        "extensions": "all",
        "caches": False,
        "sensitive": False,
    }
    assert "vault" not in manifest
    assert "secrets.enc" not in contents
    assert manifest["roots"]["home"] == str(home.resolve())
    assert manifest["roots"]["workspaces"] == {
        "workspace": str((tmp_path / "ws").resolve()),
        "workspace.iso": str((tmp_path / "ws_iso").resolve()),
    }
    assert manifest["roots"]["knowledge_sources"] == {"notes": str((tmp_path / "notes").resolve())}

    omitted = {o["what"]: o["reason"] for o in manifest["omitted"]}
    expected_omitted = {
        "secret.key",
        "config/tool_config.yaml",
        "background_tasks.db",
        "data/myext_session.json",
        "users",
        "debug",
        str((home / "data" / "gateway_tls").resolve()),
        f"knowledge.sources[notes]: {(tmp_path / 'notes').resolve()}",
        "identity: 1 token(s) de registro",
        "scheduler: tarea(s) 101, 102: comando o webhook con posibles credenciales",
        "data/embedding_cache.db",
        "knowledge/notes.db",
        "models/e5-small",
        "data/gateway_thumbs",
    }
    assert expected_omitted <= set(omitted), expected_omitted - set(omitted)
    assert omitted["data/embedding_cache.db"].startswith("caché")
    assert {r["arcname"]: r["paths"] for r in manifest["redacted"]} == {
        "config/global.yaml": ["providers.groq.api_key"],
        "agents/main/bot/config.yaml": ["channels.telegram.token"],
    }

    warnings = manifest["warnings"]
    for needle in (
        "link.txt",
        "locked.txt",
        f"incluye {(tmp_path / 'outside.txt').resolve()}, fuera del home",
        "incluye secret.key",
        "incluye config/tool_config.yaml",
        "incluye config/global.yaml",
        "incluye data/myext_session.json",
        "El historial puede contener credenciales",
    ):
        assert any(needle in w for w in warnings), needle
    assert not any("a.jpg" in w for w in warnings)  # already in its workspace

    inventory = {e["arcname"]: e for e in manifest["inventory"]}
    assert set(inventory) == set(contents) - {"manifest.json"}
    for name, entry in inventory.items():
        assert entry["size"] == len(contents[name]), name
        assert entry["sha256"] == hashlib.sha256(contents[name]).hexdigest(), name
    schemas = {d["arcname"]: d["schema"] for d in manifest["databases"]}
    assert "usuarios" in schemas["data/identity.db"]
    assert "scheduled_tasks" in schemas["data/scheduler.db"]
    assert "memory_embeddings" in schemas["data/memories.db"]

    # The live databases were not touched.
    live = sqlite3.connect(home / "data" / "identity.db")
    assert live.execute("SELECT COUNT(*) FROM tokens").fetchone() == (1,)


def test_caches_travel_only_when_asked(home: Path) -> None:
    caches = {
        "data/embedding_cache.db",
        "knowledge/notes.db",
        "models/e5-small/model.onnx",
        "data/gateway_thumbs/t.jpg",
    }
    assert not caches & set(_contents(_export()))
    with_caches = _contents(_export("--include-caches", "--output", str(home / "other")))
    assert caches <= set(with_caches)
    assert json.loads(with_caches["manifest.json"])["selection"]["caches"] is True


def test_a_workspace_that_is_the_home_never_packs_its_config_keys_or_databases(
    home: Path, tmp_path: Path
) -> None:
    _global_yaml(home, home, tmp_path / "notes")
    _export()  # a previous backup that must not travel in the next one
    contents = _contents(_export("--output", str(tmp_path / "elsewhere")))

    _assert_no_secrets(contents)
    leaked = [
        n
        for n in contents
        if n.startswith(
            (
                "workspace/config",
                "workspace/data",
                "workspace/secret.key",
                "workspace/agents",
                "workspace/backups",
                "workspace/debug",
            )
        )
    ]
    assert leaked == []
    assert "workspace/prompts/x.md" in contents  # the rest of the home is the workspace
    assert "agents/main/bot/SOUL.md" in contents


def test_a_workspace_above_a_visible_home_never_packs_the_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = tmp_path / "box"
    home = box / "inaki2"
    home.mkdir(parents=True)
    monkeypatch.setenv("INAKI_HOME", str(home))
    _build_home(home, tmp_path, workspace=box)

    contents = _contents(_export())

    _assert_no_secrets(contents)
    protected = ("config", "data", "secret.key", "agents", "ext", "knowledge", "models", "debug")
    assert not [
        n for n in contents if n.startswith(tuple(f"workspace/inaki2/{p}" for p in protected))
    ]
    assert "workspace/telegram/a.jpg" in contents


def test_an_output_folder_above_the_home_still_packs_everything(home: Path) -> None:
    contents = _contents(_export("--output", str(home.parent)))
    assert "agents/main/bot/SOUL.md" in contents
    assert "ext/myext/manifest.py" in contents


def test_an_output_folder_that_is_a_workspace_is_refused(home: Path, tmp_path: Path) -> None:
    code, output = _run("--output", str(tmp_path / "ws"))
    assert code == 1
    assert "carpeta de salida" in output
    assert not list((tmp_path / "ws").glob("inaki-backup-*"))


def test_a_running_export_makes_the_second_fail_cleanly(home: Path) -> None:
    with backup_lock(home):
        code, output = _run()
    assert code == 1
    assert "en curso" in output
    assert not list((home / "backups").glob("*.zip"))


def test_a_repeated_key_fails_without_printing_any_credential(home: Path) -> None:
    (home / "config" / "global.yaml").write_text(
        "providers:\n  groq:\n    api_key: gsk-OLD\n    api_key: gsk-NEW\n"
    )
    code, output = _run()
    assert code == 1
    assert "repetida" in output
    assert "gsk-" not in output
    assert not list((home / "backups").glob("*.zip"))


def test_invalid_config_aborts_before_packing_anything(home: Path) -> None:
    (home / "config" / "global.yaml").write_text("backup: {retention_days: nunca}\n")
    code, _ = _run()
    assert code != 0
    assert not (home / "backups").exists()


def test_an_agent_that_does_not_load_stops_the_export(home: Path) -> None:
    """Dejarlo fuera daría un backup incompleto que parece entero."""
    (home / "agents" / "main" / "roto").mkdir()
    code, output = _run()
    assert code != 0
    assert "roto" in output
    assert not (home / "backups").exists()


def test_an_include_cannot_dodge_the_rules_by_changing_case(home: Path) -> None:
    if not (home / "SECRET.KEY").exists():
        pytest.skip("case-sensitive filesystem: the other spelling is another file")
    soul = home / "agents" / "main" / "bot" / "SOUL.md"
    soul.write_text(
        soul.read_text()
        + "@include(Secret.key)\n@include(CONFIG/tool_config.yaml)\n"
        + "@include(DATA/myext_session.json)\n"
    )
    contents = _contents(_export())
    _assert_no_secrets(contents)
    assert not [n for n in contents if n.lower().startswith(("secret.key", "config/tool"))]


def test_an_export_into_the_default_folder_deletes_expired_copies_only_there(
    home: Path, tmp_path: Path
) -> None:
    backups = home / "backups"
    backups.mkdir(exist_ok=True)
    expired = backups / "inaki-backup-old-20260101-000000.zip"
    expired.write_bytes(b"old")
    stamp = time.time() - 8 * 86400
    os.utime(expired, (stamp, stamp))
    elsewhere = tmp_path / "mine"
    elsewhere.mkdir()
    theirs = elsewhere / "inaki-backup-old-20260101-000000.zip"
    theirs.write_bytes(b"old")
    os.utime(theirs, (stamp, stamp))

    _export("--output", str(elsewhere))
    assert expired.exists() and theirs.exists()  # an --output folder is never purged

    code, output = _run()
    assert code == 0, output
    assert not expired.exists()
    assert "Borradas 1 copia(s) caducadas" in output
    assert theirs.exists()
