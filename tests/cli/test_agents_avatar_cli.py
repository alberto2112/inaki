"""``inaki agents avatar`` — offline CLI over a scratch home (the autouse fixture isolates it)."""

from __future__ import annotations

import io
import os
import re
from pathlib import Path

from PIL import Image
from typer.testing import CliRunner

from inaki.cli import app


def _home() -> Path:
    home = Path(os.environ["INAKI_HOME"])
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "global.yaml").write_text(f"workspace:\n  path: {home / 'ws'}\n")
    (home / "ws").mkdir(exist_ok=True)
    for kind, agent_id in (("main", "bot"), ("sub", "helper")):
        folder = home / "agents" / kind / agent_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SOUL.md").write_text(f"---\nname: {agent_id}\ndescription: t\n---\nHola.\n")
    return home


def _png(tmp_path: Path) -> Path:
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), (200, 30, 30)).save(buf, "PNG")
    path = tmp_path / "foto.png"
    path.write_bytes(buf.getvalue())
    return path


def _run(*args: str):
    return CliRunner().invoke(app, ["agents", "avatar", *args])


def test_set_writes_the_avatar_and_prints_the_version(tmp_path: Path) -> None:
    home = _home()

    result = _run("set", "bot", str(_png(tmp_path)))

    assert result.exit_code == 0, result.output
    assert (home / "agents" / "main" / "bot" / "avatar.webp").is_file()
    assert re.search(r"\b[0-9a-f]{12}\b", result.output)


def test_set_unknown_agent_fails(tmp_path: Path) -> None:
    _home()

    result = _run("set", "nadie", str(_png(tmp_path)))

    assert result.exit_code != 0
    assert "nadie" in result.output


def test_set_sub_agent_fails(tmp_path: Path) -> None:
    _home()

    result = _run("set", "helper", str(_png(tmp_path)))

    assert result.exit_code != 0
    assert "helper" in result.output


def test_set_garbage_fails_without_writing(tmp_path: Path) -> None:
    home = _home()
    junk = tmp_path / "junk.png"
    junk.write_bytes(b"esto no es una imagen")

    result = _run("set", "bot", str(junk))

    assert result.exit_code != 0
    assert "Traceback" not in result.output
    assert not (home / "agents" / "main" / "bot" / "avatar.webp").exists()


def test_set_too_large_names_the_limit(tmp_path: Path) -> None:
    _home()
    big = tmp_path / "big.png"
    big.write_bytes(b"0" * (2 * 1024 * 1024 + 1))

    result = _run("set", "bot", str(big))

    assert result.exit_code != 0
    assert "2097152" in result.output


def test_set_missing_file_fails(tmp_path: Path) -> None:
    _home()

    result = _run("set", "bot", str(tmp_path / "no-existe.png"))

    assert result.exit_code != 0
    assert "no-existe.png" in result.output


def test_rm_removes_then_reports_there_was_none(tmp_path: Path) -> None:
    home = _home()
    assert _run("set", "bot", str(_png(tmp_path))).exit_code == 0

    first = _run("rm", "bot")
    second = _run("rm", "bot")

    assert first.exit_code == 0, first.output
    assert not (home / "agents" / "main" / "bot" / "avatar.webp").exists()
    assert "Avatar eliminado" in first.output
    assert second.exit_code == 0, second.output
    assert "no tenía" in second.output


def test_rm_unknown_agent_fails() -> None:
    _home()

    result = _run("rm", "nadie")

    assert result.exit_code != 0
    assert "nadie" in result.output


def test_help_lists_both_commands() -> None:
    result = _run("--help")

    assert result.exit_code == 0
    assert "set" in result.output and "rm" in result.output
