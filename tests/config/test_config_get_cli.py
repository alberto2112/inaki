"""``inaki config get`` — one effective value, over a scratch home."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from inaki.cli import app
from inaki.config.home import set_inaki_home


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    (h / "config" / "global.yaml").write_text(
        f"workspace:\n  path: {h / 'ws'}\n"
        "llm:\n  provider: groq\n  model: base\n"
        "providers:\n  groq:\n    api_key: sk-very-secret\n"
    )
    folder = h / "agents" / "main" / "dev"
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text("---\nname: dev\ndescription: t\n---\nHola.\n")
    (folder / "config.yaml").write_text("llm:\n  model: own\n")
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    yield h
    set_inaki_home(None)


def _get(*args: str) -> Result:
    return CliRunner().invoke(app, ["config", "get", *args])


def test_prints_only_the_value(home: Path) -> None:
    assert _get("llm.model").stdout == "base\n"
    assert _get("llm.model", "--agent", "dev").stdout == "own\n"


def test_non_text_values_are_json(home: Path) -> None:
    assert _get("admin.port").stdout == "6497\n"
    assert _get("memories.capture.enabled").stdout in ("true\n", "false\n")
    assert _get("admin.auth_key").stdout == "(sin configurar)\n"


def test_a_block_prints_its_fields(home: Path) -> None:
    result = _get("llm")
    assert "llm.model" in result.stdout
    assert "admin." not in result.stdout


def test_json_has_the_shape_of_show(home: Path) -> None:
    data = json.loads(_get("llm.model", "--agent", "dev", "--json").stdout)
    assert data == {
        "agent": "dev",
        "campos": [
            {
                "path": "llm.model",
                "valor": "own",
                "origen": "agent",
                "secreto": False,
                "configurado": True,
            }
        ],
    }


@pytest.mark.parametrize(
    "args", [["providers.groq.api_key"], ["providers"], ["providers", "--json"]]
)
def test_secrets_stay_redacted(home: Path, args: list[str]) -> None:
    result = _get(*args)
    assert result.exit_code == 0
    assert "********" in result.output
    assert "sk-very-secret" not in result.output


def test_unknown_path_suggests(home: Path) -> None:
    result = _get("llm.modelo")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "llm.model" in result.stderr


def test_unknown_agent_and_broken_config(home: Path) -> None:
    assert _get("llm.model", "--agent", "nope").exit_code == 1
    (home / "config" / "global.yaml").write_text("schedulr: {}\n")
    assert _get("llm.model").exit_code == 0  # se ignora con aviso (carga-tolerante)
    (home / "config" / "global.yaml").write_text("app: {data_dri: x}\n")
    assert _get("llm.model").exit_code == 78


def test_shows_the_value_that_applies_not_the_ignored_one(home: Path) -> None:
    (home / "config" / "global.yaml").write_text("llm: {timeout_seconds: sesenta}\n")
    result = _get("llm.timeout_seconds")
    assert result.exit_code == 0
    assert result.stdout.strip() == "60"


def test_rejects_remote(home: Path) -> None:
    result = CliRunner().invoke(app, ["--remote", "http://pi", "config", "get", "llm.model"])
    assert result.exit_code == 1
