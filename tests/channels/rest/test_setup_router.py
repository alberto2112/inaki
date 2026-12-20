"""El router del primer arranque: nada se ve ni se cambia sin la sesión del código."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from inaki.channels.rest.ports import FirstRunError
from inaki.channels.rest.routers.setup import COOKIE, create_setup_app
from inaki.channels.rest.setup_gate import SetupGate


class _FakeFirstRun:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.fail_test = False

    def providers(self) -> list[dict[str, Any]]:
        return [{"id": "anthropic", "label": "Anthropic", "needs_key": True}]

    def tones(self) -> list[str]:
        return ["Cercano"]

    async def test_llm(self, **kw: Any) -> None:
        self.calls.append(("test_llm", kw))
        if self.fail_test:
            raise FirstRunError("La clave no es válida.")

    async def test_embedding(self, **kw: Any) -> None:
        self.calls.append(("test_embedding", kw))
        if self.fail_test:
            raise FirstRunError("El servidor de embeddings no respondió.")

    async def finish(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("finish", kw))
        return {"agent": kw["agent_name"], "pairing": {"address": f"https://{kw['host']}:6510"}}

    def pairing(self, address: str) -> dict[str, Any]:
        self.calls.append(("pairing", address))
        return {"address": address, "qr_svg": "<svg/>"}

    def start_model_download(self) -> None:
        self.calls.append(("download", None))

    def status(self) -> dict[str, Any]:
        return {"configured": False, "model": {"state": "downloading"}}

    def request_start(self) -> None:
        self.calls.append(("start", None))


@pytest.fixture
def setup() -> tuple[TestClient, SetupGate, _FakeFirstRun]:
    gate = SetupGate(announce=lambda _code: None)
    first_run = _FakeFirstRun()
    app: FastAPI = create_setup_app(first_run, gate)
    return TestClient(app), gate, first_run


_FINISH = {
    "provider": "anthropic",
    "api_key": "k",
    "model": "m",
    "agent_name": "Iñaki",
    "tone": "Cercano",
    "user_name": "Alberto",
}


def test_page_is_served_without_a_session(setup):
    client, _, _ = setup
    response = client.get("/setup")
    assert response.status_code == 200
    assert "<title>" in response.text


def test_root_redirects_to_the_page(setup):
    client, _, _ = setup
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/setup"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/setup/api/options", None),
        ("get", "/setup/api/status", None),
        ("post", "/setup/api/llm/test", {"provider": "anthropic", "model": "m"}),
        ("post", "/setup/api/finish", _FINISH),
        ("get", "/setup/api/pairing?address=https://x:1", None),
        ("post", "/setup/api/model/retry", None),
        ("post", "/setup/api/start", None),
    ],
)
def test_every_api_route_needs_the_session(setup, method, path, body):
    client, _, first_run = setup
    response = client.request(method, path, json=body)
    assert response.status_code == 401
    assert first_run.calls == []


def test_state_tells_whether_the_browser_is_in(setup):
    client, gate, _ = setup
    assert client.get("/setup/api/state").json() == {"authenticated": False}
    client.post("/setup/api/unlock", json={"code": gate.code})
    assert client.get("/setup/api/state").json() == {"authenticated": True}


def test_unlock_sets_an_http_only_cookie(setup):
    client, gate, first_run = setup
    response = client.post("/setup/api/unlock", json={"code": gate.code})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=") and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert first_run.calls == [], "nada se descarga hasta saber qué embeddings se eligieron"
    assert client.get("/setup/api/options").json() == {
        "providers": first_run.providers(),
        "tones": ["Cercano"],
    }


def test_wrong_code_is_401_with_a_message_and_starts_nothing(setup):
    client, gate, first_run = setup
    wrong = "000000" if gate.code != "000000" else "111111"
    response = client.post("/setup/api/unlock", json={"code": wrong})
    assert response.status_code == 401
    assert "Quedan 4" in response.json()["detail"]
    assert first_run.calls == []


def test_lockout_is_429_and_a_used_code_is_409(setup):
    client, gate, _ = setup
    wrong = "000000" if gate.code != "000000" else "111111"
    for _ in range(4):
        client.post("/setup/api/unlock", json={"code": wrong})
    assert client.post("/setup/api/unlock", json={"code": wrong}).status_code == 429

    other = SetupGate(announce=lambda _code: None)
    client2 = TestClient(create_setup_app(_FakeFirstRun(), other))
    client2.post("/setup/api/unlock", json={"code": other.code})
    assert (
        TestClient(client2.app).post("/setup/api/unlock", json={"code": other.code}).status_code
        == 409
    )


def test_a_failed_provider_test_is_422_with_the_message_for_the_person(setup):
    client, gate, first_run = setup
    client.post("/setup/api/unlock", json={"code": gate.code})
    first_run.fail_test = True
    response = client.post("/setup/api/llm/test", json={"provider": "anthropic", "model": "m"})
    assert response.status_code == 422
    assert response.json()["detail"] == "La clave no es válida."


def test_finish_passes_the_host_the_browser_used_without_its_port(setup):
    client, gate, first_run = setup
    client.post("/setup/api/unlock", json={"code": gate.code})
    response = client.post("/setup/api/finish", json=_FINISH, headers={"host": "192.168.1.42:6497"})
    assert response.status_code == 200
    assert response.json()["pairing"]["address"] == "https://192.168.1.42:6510"
    name, kw = first_run.calls[-2]
    assert name == "finish" and kw["host"] == "192.168.1.42" and kw["base_url"] is None


def test_pairing_retry_and_start_reach_the_service(setup):
    client, gate, first_run = setup
    client.post("/setup/api/unlock", json={"code": gate.code})
    assert client.get("/setup/api/pairing", params={"address": "https://vps:6510"}).json() == {
        "address": "https://vps:6510",
        "qr_svg": "<svg/>",
    }
    assert client.post("/setup/api/model/retry").status_code == 200
    assert client.post("/setup/api/start").status_code == 200
    assert first_run.calls[-3:] == [
        ("pairing", "https://vps:6510"),
        ("download", None),
        ("start", None),
    ]


_EMBEDDING = {"provider": "emb", "base_url": " http://10.0.0.5/v1 ", "api_key": "k", "model": " m "}


def test_unlocking_does_not_start_the_model_download(setup):
    client, gate, fake = setup
    client.post("/setup/api/unlock", json={"code": gate.code})
    assert ("download", None) not in fake.calls


def test_finish_passes_the_embeddings_choice_and_then_prepares_the_model(setup):
    client, gate, fake = setup
    client.post("/setup/api/unlock", json={"code": gate.code})
    body = {
        "provider": "anthropic", "api_key": "sk", "model": "m",
        "agent_name": "Iñaki", "tone": "Cercano", "user_name": "Ana",
    }  # fmt: skip
    assert client.post("/setup/api/finish", json=body).status_code == 200
    assert fake.calls[-2][1]["embedding"] is None
    assert fake.calls[-1] == ("download", None)

    client.post("/setup/api/finish", json={**body, "embedding": _EMBEDDING})
    assert fake.calls[-2][1]["embedding"] == {
        "provider": "emb", "base_url": "http://10.0.0.5/v1", "api_key": "k", "model": "m",
    }  # fmt: skip


def test_the_embeddings_server_can_be_tested_and_a_failure_is_explained(setup):
    client, gate, fake = setup
    assert client.post("/setup/api/embedding/test", json={}).status_code == 401
    client.post("/setup/api/unlock", json={"code": gate.code})
    body = {"provider": "anthropic", "api_key": "sk", "model": "m", "embedding": _EMBEDDING}
    assert client.post("/setup/api/embedding/test", json=body).json() == {"ok": True}
    name, kw = fake.calls[-1]
    assert name == "test_embedding" and kw["embedding"]["provider"] == "emb"
    assert kw["provider"] == "anthropic" and kw["api_key"] == "sk"
    fake.fail_test = True
    response = client.post("/setup/api/embedding/test", json=body)
    assert response.status_code == 422 and "no respondió" in response.json()["detail"]
