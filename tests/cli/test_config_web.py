"""``inaki config web``: loopback sin auth; fuera de loopback, ``admin.auth_key`` obligatoria."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from inaki.channels import register_installed_channels
from inaki.cli import app
from inaki.cli.config_web import build_app, is_loopback
from inaki.config.home import set_inaki_home
from tests.agents_on_disk import write_agent


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    register_installed_channels()
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    (h / "agents").mkdir()
    (h / "config" / "global.yaml").write_text("app:\n  default_agent: dev\n")
    write_agent(h / "agents", "dev", "id: dev\nname: Dev\ndescription: d\n")
    set_inaki_home(h)
    yield h
    set_inaki_home(None)
    os.environ.pop("INAKI_HOME", None)


def test_loopback_is_localhost_only() -> None:
    assert is_loopback("127.0.0.1") and is_loopback("localhost") and is_loopback("::1")
    assert not is_loopback("0.0.0.0") and not is_loopback("192.168.1.10")


async def test_on_loopback_does_not_require_key(home: Path) -> None:
    web = build_app(host="127.0.0.1", auth_key=None)
    async with AsyncClient(transport=ASGITransport(app=web), base_url="http://t") as ac:
        r = await ac.get("/admin/config/agents")
    assert r.status_code == 200 and r.json()["agents"] == ["dev"]


async def test_outside_loopback_requires_admin_key(home: Path) -> None:
    web = build_app(host="0.0.0.0", auth_key="k-lan")
    async with AsyncClient(transport=ASGITransport(app=web), base_url="http://t") as ac:
        without = await ac.get("/admin/config/agents")
        with_ = await ac.get("/admin/config/agents", headers={"X-Admin-Key": "k-lan"})
    assert without.status_code == 401
    assert with_.status_code == 200


def test_outside_loopback_without_configured_key_does_not_start(home: Path) -> None:
    with pytest.raises(ValueError, match="admin.auth_key"):
        build_app(host="0.0.0.0", auth_key=None)

    with patch("uvicorn.run") as run:
        result = CliRunner().invoke(
            app, ["--home", str(home), "config", "web", "--host", "0.0.0.0"]
        )
    assert result.exit_code == 1, result.output
    assert "admin.auth_key" in result.output
    run.assert_not_called()


def test_outside_loopback_with_key_in_global_starts(home: Path) -> None:
    (home / "config" / "global.yaml").write_text(
        "app:\n  default_agent: dev\nadmin:\n  auth_key: k-lan\n"
    )
    with patch("uvicorn.run") as run:
        result = CliRunner().invoke(
            app, ["--home", str(home), "config", "web", "--host", "0.0.0.0", "--port", "7000"]
        )
    assert result.exit_code == 0, result.output
    assert "con X-Admin-Key" in result.output
    run.assert_called_once()
    assert run.call_args.kwargs["host"] == "0.0.0.0" and run.call_args.kwargs["port"] == 7000
    assert run.call_args.args[0].state.admin_auth_key == "k-lan"
