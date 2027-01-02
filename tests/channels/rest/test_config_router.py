"""``/admin/config``: vista efectiva con origen y schema, edición validada, los dos modos."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from inaki.channels import register_installed_channels
from inaki.channels.rest.app import create_admin_app
from inaki.channels.rest.routers.config import router
from inaki.channels.rest.routers.deps import check_admin_auth
from inaki.config.home import set_inaki_home
from inaki.config.wiring import build_config_web
from tests.agents_on_disk import write_agent, read_agent

KEY = "clave-test"


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    """Un home con global + un agente con Telegram y un sub-agente, que el loader carga."""
    register_installed_channels()
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    (h / "agents").mkdir(parents=True)
    (h / "config" / "global.yaml").write_text(
        "app:\n  default_agent: dev\n"
        "providers:\n  openrouter:\n    api_key: sk-real\n"
        "llm:\n  provider: openrouter\n  model: base\n"
        "admin:\n  auth_key: k\n"
    )
    write_agent(
        h / "agents",
        "dev",
        "id: dev\nname: Dev\ndescription: Dev\nllm:\n  model: override\n"
        "channels:\n  telegram:\n    token: '123:abc'\n",
    )
    write_agent(h / "agents", "worker", "id: worker\nname: Worker\ndescription: W\n", sub=True)
    set_inaki_home(h)
    yield h
    set_inaki_home(None)


@pytest.fixture
def daemon_app(home: Path) -> FastAPI:
    return create_admin_app(
        MagicMock(), admin_auth_key=KEY, config_web=build_config_web(daemon=True)
    )


@pytest.fixture
def standalone_app(home: Path) -> FastAPI:
    app = FastAPI()
    app.state.config_web = build_config_web(daemon=False)
    app.dependency_overrides[check_admin_auth] = lambda: None
    app.include_router(router)
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _field(d: dict, path: str) -> dict:
    return next(c for c in d["campos"] if c["path"] == path)


async def test_in_daemon_requires_key_and_lists_agents(daemon_app: FastAPI) -> None:
    async with _client(daemon_app) as ac:
        assert (await ac.get("/admin/config/agents")).status_code == 401
        r = await ac.get("/admin/config/agents", headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert r.json() == {"agents": ["dev"], "sub_agents": ["worker"], "daemon": True, "avisos": []}


async def test_view_brings_origin_schema_and_redacted_secrets(daemon_app: FastAPI) -> None:
    async with _client(daemon_app) as ac:
        r = await ac.get("/admin/config/effective?agent=dev", headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    d = r.json()
    model = _field(d, "llm.model")
    assert model["valor"] == "override" and model["origen"] == "agent"
    assert model["tipo"] == "str" and "modelo" in model["doc"].lower()
    assert _field(d, "llm.provider")["origen"] == "global"
    assert _field(d, "llm.temperature")["origen"] == "default"
    token = _field(d, "channels.telegram.token")
    assert token["secreto"] and token["valor"] == "********" and token["configurado"]
    assert token["doc"].startswith("Token del bot"), "la ayuda del canal llega por comodín"
    assert _field(d, "providers.openrouter.api_key")["valor"] == "********"
    assert "sk-real" not in r.text and "123:abc" not in r.text


async def test_valid_put_writes_validates_and_returns_new_view(
    daemon_app: FastAPI, home: Path
) -> None:
    body = {
        "layer": "agent",
        "agent_id": "dev",
        "cambios": {"llm.temperature": 0.1},
        "heredar": ["llm.model"],
    }
    async with _client(daemon_app) as ac:
        r = await ac.put("/admin/config/layer", json=body, headers={"X-Admin-Key": KEY})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["cambiados"] == ["llm.temperature"] and d["heredados"] == ["llm.model"]
    assert (
        _field(d, "llm.model")["valor"] == "base" and _field(d, "llm.model")["origen"] == "global"
    )
    assert _field(d, "llm.temperature")["origen"] == "agent"
    assert read_agent(home / "agents", "dev")["llm"] == {"temperature": 0.1}


async def test_put_rejected_by_loader_returns_422_and_does_not_touch_disk(
    standalone_app: FastAPI, home: Path
) -> None:
    before = (home / "config" / "global.yaml").read_text()
    async with _client(standalone_app) as ac:
        r = await ac.put(
            "/admin/config/layer", json={"layer": "global", "cambios": {"llm.modle": "x"}}
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "config_invalida"
    assert "modle" in r.json()["detail"]["mensaje"]
    assert (home / "config" / "global.yaml").read_text() == before


async def test_standalone_does_not_ask_for_key_and_serves_the_ui(standalone_app: FastAPI) -> None:
    async with _client(standalone_app) as ac:
        agents = await ac.get("/admin/config/agents")
        ui = await ac.get("/admin/config/ui")
    assert agents.status_code == 200 and agents.json()["daemon"] is False
    assert ui.status_code == 200 and "Inaki · Config" in ui.text
    assert "text/html" in ui.headers["content-type"]


async def test_without_config_web_mounted_responds_503() -> None:
    app = create_admin_app(MagicMock(), admin_auth_key=KEY)
    async with _client(app) as ac:
        r = await ac.get("/admin/config/agents", headers={"X-Admin-Key": KEY})
    assert r.status_code == 503


# --- agentes y providers (fase 11c) ------------------------------------------


async def test_create_agent_validates_and_jumps_to_list(daemon_app: FastAPI, home: Path) -> None:
    body = {"agent_id": "nuevo", "name": "Nuevo", "description": "d", "system_prompt": "Sos Nuevo."}
    async with _client(daemon_app) as ac:
        r = await ac.post("/admin/config/agents", json=body, headers={"X-Admin-Key": KEY})
        dup = await ac.post("/admin/config/agents", json=body, headers={"X-Admin-Key": KEY})
        bad = await ac.post(
            "/admin/config/agents",
            json={"agent_id": "con espacios", "name": "x"},
            headers={"X-Admin-Key": KEY},
        )
    assert r.status_code == 201, r.text
    assert r.json() == {"creado": "nuevo", "agents": ["dev", "nuevo"], "sub_agents": ["worker"]}
    assert read_agent(home / "agents", "nuevo")["system_prompt"] == "Sos Nuevo."
    assert dup.status_code == 409 and "ya existe" in dup.json()["detail"]
    assert bad.status_code == 422


async def test_delete_agent_respects_default_and_deletes_the_rest(
    standalone_app: FastAPI, home: Path
) -> None:
    async with _client(standalone_app) as ac:
        default = await ac.delete("/admin/config/agents/dev")
        sub = await ac.delete("/admin/config/agents/worker?sub_agent=true")
        phantom = await ac.delete("/admin/config/agents/fantasma")
    assert default.status_code == 422 and default.json()["detail"]["error"] == "en_uso"
    assert (home / "agents" / "main" / "dev" / "SOUL.md").exists()
    assert sub.status_code == 200 and sub.json()["sub_agents"] == []
    assert not (home / "agents" / "sub" / "worker").exists()
    assert phantom.status_code == 404


async def test_providers_list_save_and_delete_with_guard(
    standalone_app: FastAPI, home: Path
) -> None:
    async with _client(standalone_app) as ac:
        items = await ac.get("/admin/config/providers")
        created = await ac.put(
            "/admin/config/providers/ollama", json={"base_url": "http://pi:11434", "api_key": ""}
        )
        in_use = await ac.delete("/admin/config/providers/openrouter")
        removed = await ac.delete("/admin/config/providers/ollama")
    assert items.status_code == 200
    assert items.json()["providers"] == [
        {"key": "openrouter", "type": None, "base_url": None, "tiene_api_key": True}
    ]
    assert "sk-real" not in items.text
    assert created.status_code == 200 and [p["key"] for p in created.json()["providers"]] == [
        "ollama",
        "openrouter",
    ]
    assert in_use.status_code == 422 and "global:llm.provider" in in_use.json()["detail"]["mensaje"]
    assert removed.status_code == 200 and [p["key"] for p in removed.json()["providers"]] == [
        "openrouter"
    ]
    assert "ollama" not in (home / "config" / "global.yaml").read_text()


async def test_view_marks_the_fields_an_agent_cannot_override(
    daemon_app: FastAPI, home: Path
) -> None:
    """``solo_global`` sale del schema: lo mismo que el loader rechaza en una capa de agente."""
    with (home / "config" / "global.yaml").open("a") as f:
        f.write("photos:\n  enabled: false\n")
    async with _client(daemon_app) as ac:
        r = await ac.get("/admin/config/effective?agent=dev", headers={"X-Admin-Key": KEY})
    d = r.json()
    assert _field(d, "app.default_agent")["solo_global"] is True
    assert _field(d, "scheduler.enabled")["solo_global"] is True
    assert _field(d, "photos.enabled")["solo_global"] is True, "bloque mixto: solo scene se pisa"
    assert _field(d, "llm.model")["solo_global"] is False
    assert _field(d, "channels.telegram.token")["solo_global"] is False
    assert _field(d, "providers.openrouter.api_key")["solo_global"] is False
    assert _field(d, "name")["solo_global"] is False


async def test_ui_only_calls_endpoints_the_admin_server_has(daemon_app: FastAPI) -> None:
    """La página no tiene build ni tests de JS: una ruta mal escrita solo se vería al hacer clic."""
    async with _client(daemon_app) as ac:
        html = (await ac.get("/admin/config/ui")).text
        paths = (await ac.get("/openapi.json")).json()["paths"]
    called = set(re.findall(r"api\([`'\"](/[^`'\"?$]+)", html))
    assert "/admin/config/layer" in called, "el patrón ya no encuentra las llamadas de la página"
    known = {p.split("{")[0] for p in paths}
    assert called <= known, called - known


async def test_prompt_variables_come_from_the_kernel_catalog(daemon_app: FastAPI) -> None:
    from inaki.kernel.domain.agent_context import PROMPT_VARIABLES

    async with _client(daemon_app) as ac:
        assert (await ac.get("/admin/config/prompt-variables")).status_code == 401
        r = await ac.get("/admin/config/prompt-variables", headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert r.json()["variables"] == [{"nombre": v.name, "doc": v.doc} for v in PROMPT_VARIABLES]
