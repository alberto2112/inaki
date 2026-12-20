"""``/v1/agents/{id}/avatar`` (GET público para el usuario, PUT/DELETE solo operador),
``require_operator`` y el campo ``avatar`` de ``/v1/me`` y del emparejado."""

from __future__ import annotations

import io
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from PIL import Image
from starlette.requests import Request

from inaki.agents.avatar import AgentAvatars
from inaki.channels.gateway.auth import Authenticated, Authenticator, make_require_operator
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from inaki.kernel.ports.agent_avatar_port import AvatarImage
from inaki.shared.errors import AgentNotFoundError, AvatarTooLargeError, InvalidAvatarImageError
from tests.channels.gateway.conftest import link
from tests.conftest import FakeIdentityGate

LUIS = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
ANA_ONLY = ResolvedUser(user_id="oli", name="Oli", role=UserRole.OPERATOR, agents=("ana",))
LIMIT = 100


class FakeAvatars:
    """``IAgentAvatars`` en memoria; ``set`` acepta ``b"ok:<x>"`` y rechaza lo demás."""

    max_bytes = LIMIT

    def __init__(self, known: tuple[str, ...] = ("dev", "ana")) -> None:
        self.known = known
        self.files: dict[str, bytes] = {}

    def _check(self, agent_id: str) -> None:
        if agent_id not in self.known:
            raise AgentNotFoundError(agent_id)

    def get(self, agent_id: str) -> AvatarImage | None:
        self._check(agent_id)
        data = self.files.get(agent_id)
        return None if data is None else AvatarImage(data=data, version=f"v{len(data)}")

    def version(self, agent_id: str) -> str | None:
        image = self.get(agent_id)
        return None if image is None else image.version

    def set(self, agent_id: str, data: bytes) -> str:
        self._check(agent_id)
        if len(data) > self.max_bytes:
            raise AvatarTooLargeError(len(data), self.max_bytes)
        if not data.startswith(b"ok:"):
            raise InvalidAvatarImageError("no")
        self.files[agent_id] = data
        return f"v{len(data)}"

    def remove(self, agent_id: str) -> bool:
        self._check(agent_id)
        return self.files.pop(agent_id, None) is not None


@pytest.fixture
def avatars() -> FakeAvatars:
    return FakeAvatars()


@pytest.fixture
def api(
    make_client: Callable[..., TestClient],
    avatars: FakeAvatars,
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> TestClient:
    client = make_client(avatars=avatars)
    client.headers_marta = link(store, fake_identity_gate, marta, "d-m", "tok-m")  # type: ignore[attr-defined]
    client.headers_luis = link(store, fake_identity_gate, LUIS, "d-l", "tok-l")  # type: ignore[attr-defined]
    client.headers_oli = link(store, fake_identity_gate, ANA_ONLY, "d-o", "tok-o")  # type: ignore[attr-defined]
    return client


def _h(api: TestClient, who: str) -> dict[str, str]:
    return getattr(api, f"headers_{who}")  # type: ignore[no-any-return]


def test_get_serves_webp_with_cache_and_security_headers(
    api: TestClient, avatars: FakeAvatars
) -> None:
    avatars.files["dev"] = b"ok:imagen"
    r = api.get("/v1/agents/dev/avatar", headers=_h(api, "luis"))
    assert r.status_code == 200
    assert r.content == b"ok:imagen"
    assert r.headers["content-type"] == "image/webp"
    assert r.headers["etag"] == '"v9"'
    assert r.headers["cache-control"] == "private, no-cache"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"


def test_get_returns_304_on_matching_etag(api: TestClient, avatars: FakeAvatars) -> None:
    avatars.files["dev"] = b"ok:imagen"
    r = api.get("/v1/agents/dev/avatar", headers={**_h(api, "luis"), "If-None-Match": '"v9"'})
    assert r.status_code == 304
    assert r.content == b""
    assert r.headers["etag"] == '"v9"'
    stale = api.get("/v1/agents/dev/avatar", headers={**_h(api, "luis"), "If-None-Match": '"otra"'})
    assert stale.status_code == 200


def test_get_404_without_avatar_or_agent_not_allowed_or_unknown(
    api: TestClient, avatars: FakeAvatars
) -> None:
    avatars.files["ana"] = b"ok:x"
    assert api.get("/v1/agents/dev/avatar", headers=_h(api, "luis")).status_code == 404
    # Luis only has "dev": "ana" has an avatar but he must not learn it exists.
    denied = api.get("/v1/agents/ana/avatar", headers=_h(api, "luis"))
    unknown = api.get("/v1/agents/nadie/avatar", headers=_h(api, "marta"))
    assert denied.status_code == unknown.status_code == 404
    assert denied.json()["error"] == unknown.json()["error"] == "agente_no_encontrado"


def test_get_requires_authentication(api: TestClient) -> None:
    assert api.get("/v1/agents/dev/avatar").status_code == 401


def test_put_by_operator_stores_and_get_returns_it(api: TestClient) -> None:
    r = api.put("/v1/agents/dev/avatar", content=b"ok:nuevo", headers=_h(api, "marta"))
    assert r.status_code == 200
    assert r.json() == {"avatar": "v8"}
    got = api.get("/v1/agents/dev/avatar", headers=_h(api, "luis"))
    assert got.status_code == 200 and got.content == b"ok:nuevo"


def test_put_by_non_operator_is_403_and_stores_nothing(
    api: TestClient, avatars: FakeAvatars
) -> None:
    r = api.put("/v1/agents/dev/avatar", content=b"ok:nuevo", headers=_h(api, "luis"))
    assert r.status_code == 403
    assert r.json()["error"] == "solo_operadores"
    assert avatars.files == {}


def test_put_unreachable_agent_is_404_even_for_operator_or_non_operator(
    api: TestClient, avatars: FakeAvatars
) -> None:
    # An operator limited to "ana" cannot touch "dev": 404, nothing stored.
    assert (
        api.put("/v1/agents/dev/avatar", content=b"ok:x", headers=_h(api, "oli")).status_code == 404
    )
    # A non-operator probing an agent it cannot see gets 404, never 403.
    assert (
        api.put("/v1/agents/ana/avatar", content=b"ok:x", headers=_h(api, "luis")).status_code
        == 404
    )
    assert avatars.files == {}


def test_put_too_large_is_413_by_content_length_and_by_stream(
    api: TestClient, avatars: FakeAvatars
) -> None:
    big = b"ok:" + b"x" * LIMIT
    r = api.put("/v1/agents/dev/avatar", content=big, headers=_h(api, "marta"))
    assert r.status_code == 413
    assert r.json()["error"] == "avatar_demasiado_grande"

    def chunks():  # no Content-Length: chunked, so the cap must hold while reading
        yield b"ok:" + b"x" * (LIMIT // 2)
        yield b"y" * LIMIT

    streamed = api.put("/v1/agents/dev/avatar", content=chunks(), headers=_h(api, "marta"))
    assert streamed.status_code == 413
    assert avatars.files == {}


def test_put_garbage_is_400(api: TestClient, avatars: FakeAvatars) -> None:
    r = api.put("/v1/agents/dev/avatar", content=b"basura", headers=_h(api, "marta"))
    assert r.status_code == 400
    assert r.json()["error"] == "imagen_invalida"
    assert avatars.files == {}


def test_delete_by_operator_is_204_and_idempotent(api: TestClient, avatars: FakeAvatars) -> None:
    avatars.files["dev"] = b"ok:x"
    assert api.delete("/v1/agents/dev/avatar", headers=_h(api, "marta")).status_code == 204
    assert api.get("/v1/agents/dev/avatar", headers=_h(api, "marta")).status_code == 404
    assert api.delete("/v1/agents/dev/avatar", headers=_h(api, "marta")).status_code == 204


def test_delete_gates(api: TestClient, avatars: FakeAvatars) -> None:
    avatars.files["dev"] = b"ok:x"
    assert api.delete("/v1/agents/dev/avatar", headers=_h(api, "luis")).status_code == 403
    assert api.delete("/v1/agents/dev/avatar", headers=_h(api, "oli")).status_code == 404
    assert api.delete("/v1/agents/dev/avatar").status_code == 401
    assert "dev" in avatars.files


def test_me_lists_avatar_version_per_agent(api: TestClient, avatars: FakeAvatars) -> None:
    before = api.get("/v1/me", headers=_h(api, "marta")).json()
    assert [a["avatar"] for a in before["agentes"]] == [None, None]
    avatars.files["ana"] = b"ok:12"
    after = api.get("/v1/me", headers=_h(api, "marta")).json()
    assert {a["id"]: a["avatar"] for a in after["agentes"]} == {"ana": "v5", "dev": None}
    # The rest of the payload is untouched.
    assert after["usuario"] == {"id": "marta", "nombre": "Marta", "rol": "operator"}
    assert set(after["agentes"][0]) == {"id", "nombre", "descripcion", "avatar"}


def test_me_avatar_is_null_for_agent_without_folder(
    make_client: Callable[..., TestClient],
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
    client = make_client(avatars=FakeAvatars(known=("ana",)))  # "dev" has no folder
    headers = link(store, fake_identity_gate, marta, "d-m", "tok-m")
    agents = client.get("/v1/me", headers=headers).json()["agentes"]
    assert {a["id"]: a["avatar"] for a in agents} == {"ana": None, "dev": None}


def test_pairing_response_includes_avatar(
    make_client: Callable[..., TestClient],
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
    avatars = FakeAvatars()
    avatars.files["dev"] = b"ok:abc"
    fake_identity_gate.register_token("reg-1", marta)
    client = make_client(avatars=avatars)
    r = client.post("/v1/pair", json={"token_registro": "reg-1", "nombre_dispositivo": "Tel"})
    assert r.status_code == 200
    body = r.json()
    assert {a["id"]: a["avatar"] for a in body["agentes"]} == {"ana": None, "dev": "v6"}
    assert {"token_dispositivo", "device_id", "usuario"} <= set(body)


def test_avatar_routes_absent_without_port(
    make_client: Callable[..., TestClient],
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
    client = make_client()
    headers = link(store, fake_identity_gate, marta, "d-m", "tok-m")
    assert client.get("/v1/agents/dev/avatar", headers=headers).status_code == 404
    assert client.get("/v1/me", headers=headers).json()["agentes"][0]["avatar"] is None


def test_require_operator_dependency(
    store: SqliteDevices, fake_identity_gate: FakeIdentityGate, marta: ResolvedUser
) -> None:
    authenticator = Authenticator(store, fake_identity_gate)

    async def authenticated(request: Request) -> Authenticated:
        return await authenticator.authenticate(request.headers.get("Authorization"))

    app = FastAPI()
    require_operator = make_require_operator(authenticated)

    @app.get("/only-ops")
    async def only_ops(user: ResolvedUser = Depends(require_operator)) -> dict[str, str]:
        return {"user": user.user_id}

    @app.exception_handler(ErrorApi)
    async def _handler(_: Request, exc: ErrorApi) -> JSONResponse:
        return JSONResponse({"error": exc.error}, status_code=exc.status)

    client = TestClient(app)
    ok = link(store, fake_identity_gate, marta, "d-m", "tok-m")
    guest = link(store, fake_identity_gate, LUIS, "d-l", "tok-l")
    assert client.get("/only-ops", headers=ok).json() == {"user": "marta"}
    forbidden = client.get("/only-ops", headers=guest)
    assert forbidden.status_code == 403 and forbidden.json() == {"error": "solo_operadores"}


def _png(side: int = 40) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (side * 2, side), "red").save(buffer, "PNG")
    return buffer.getvalue()


def test_real_avatars_png_put_yields_webp_get(
    make_client: Callable[..., TestClient],
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
    tmp_path: Path,
) -> None:
    folders = {"dev": tmp_path / "dev", "ana": tmp_path / "ana"}
    for folder in folders.values():
        folder.mkdir()
    client = make_client(avatars=AgentAvatars(folders.get))
    headers = link(store, fake_identity_gate, marta, "d-m", "tok-m")
    put = client.put("/v1/agents/dev/avatar", content=_png(), headers=headers)
    assert put.status_code == 200
    got = client.get("/v1/agents/dev/avatar", headers=headers)
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/webp"
    assert got.headers["etag"] == f'"{put.json()["avatar"]}"'
    with Image.open(io.BytesIO(got.content)) as image:
        assert image.format == "WEBP" and image.size == (512, 512)
    me = client.get("/v1/me", headers=headers).json()["agentes"]
    assert {a["id"]: a["avatar"] for a in me}["dev"] == put.json()["avatar"]
