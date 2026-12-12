"""Rate limit en memoria por IP del cliente."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from inaki.channels.gateway.rate_limit import IpLimiter


def test_limits_by_ip_and_window_expires() -> None:
    now_ts = [0.0]
    lim = IpLimiter(2, window=60.0, clock=lambda: now_ts[0])

    assert lim.allow("1.1.1.1") and lim.allow("1.1.1.1")
    assert not lim.allow("1.1.1.1")
    assert lim.allow("2.2.2.2")  # otra IP, otro cupo
    now_ts[0] = 61.0
    assert lim.allow("1.1.1.1")


def test_global_limit_429_with_stable_error(make_client: Callable[..., TestClient]) -> None:
    c = make_client(rate_limit_per_minute=3)

    codes = [c.get("/v1/me").status_code for _ in range(5)]

    assert codes == [401, 401, 401, 429, 429]
    r = c.get("/v1/me")
    assert r.json()["error"] == "limite_excedido"
    assert "Retry-After" in r.headers


def test_ip_comes_from_cf_connecting_ip(make_client: Callable[..., TestClient]) -> None:
    c = make_client(rate_limit_per_minute=1)

    assert c.get("/v1/me", headers={"CF-Connecting-IP": "9.9.9.9"}).status_code == 401
    assert c.get("/v1/me", headers={"CF-Connecting-IP": "9.9.9.9"}).status_code == 429
    # Otra IP anunciada por Cloudflare tiene su propio cupo.
    assert c.get("/v1/me", headers={"CF-Connecting-IP": "8.8.8.8"}).status_code == 401


def test_pair_has_stricter_limit(make_client: Callable[..., TestClient]) -> None:
    c = make_client(rate_limit_per_minute=1000, pair_limit_per_minute=2)
    body = {"token_registro": "x", "nombre_dispositivo": "P"}

    codes = [c.post("/v1/pair", json=body).status_code for _ in range(3)]

    assert codes == [401, 401, 429]
    assert c.get("/v1/me").status_code == 401  # el resto de rutas no se ve afectado


def test_keys_have_cap_and_least_used_is_evicted() -> None:
    now_ts = [0.0]
    lim = IpLimiter(1, window=3600.0, clock=lambda: now_ts[0], max_keys=2)

    assert lim.allow("a")
    assert lim.allow("b")
    assert not lim.allow("a")  # "a" se usó recién: "b" pasa a ser la menos usada
    assert lim.allow("c")  # tercera clave dentro de la ventana: sale "b", no "a"

    assert len(lim._events) == 2  # noqa: SLF001
    assert not lim.allow("a")  # "a" conserva su cuenta
    assert lim.allow("b")  # "b" se descartó: vuelve con cupo nuevo


def test_reserve_also_respects_key_cap() -> None:
    lim = IpLimiter(5, window=3600.0, clock=lambda: 0.0, max_keys=3)

    for i in range(100):
        assert lim.reserve(f"ip{i}") is not None

    assert len(lim._events) == 3  # noqa: SLF001


def test_client_ip_ignores_cf_if_not_trusted() -> None:
    from starlette.requests import Request

    from inaki.channels.gateway.app import client_ip

    scope = {
        "type": "http",
        "headers": [(b"cf-connecting-ip", b"203.0.113.9")],
        "client": ("198.51.100.4", 5555),
    }
    request = Request(scope)
    assert client_ip(request) == "203.0.113.9"
    assert client_ip(request, trust_cf=False) == "198.51.100.4"
