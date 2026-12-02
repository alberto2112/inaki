"""Rate limit en memoria por IP del cliente."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from inaki.channels.android.ratelimit import LimitadorPorIp


def test_limita_por_ip_y_expira_la_ventana() -> None:
    ahora = [0.0]
    lim = LimitadorPorIp(2, ventana=60.0, reloj=lambda: ahora[0])

    assert lim.permitir("1.1.1.1") and lim.permitir("1.1.1.1")
    assert not lim.permitir("1.1.1.1")
    assert lim.permitir("2.2.2.2")  # otra IP, otro cupo
    ahora[0] = 61.0
    assert lim.permitir("1.1.1.1")


def test_limite_global_429_con_error_estable(hacer_cliente: Callable[..., TestClient]) -> None:
    c = hacer_cliente(rate_limit_per_minute=3)

    codigos = [c.get("/v1/me").status_code for _ in range(5)]

    assert codigos == [401, 401, 401, 429, 429]
    r = c.get("/v1/me")
    assert r.json()["error"] == "limite_excedido"
    assert "Retry-After" in r.headers


def test_la_ip_sale_de_cf_connecting_ip(hacer_cliente: Callable[..., TestClient]) -> None:
    c = hacer_cliente(rate_limit_per_minute=1)

    assert c.get("/v1/me", headers={"CF-Connecting-IP": "9.9.9.9"}).status_code == 401
    assert c.get("/v1/me", headers={"CF-Connecting-IP": "9.9.9.9"}).status_code == 429
    # Otra IP anunciada por Cloudflare tiene su propio cupo.
    assert c.get("/v1/me", headers={"CF-Connecting-IP": "8.8.8.8"}).status_code == 401


def test_pair_tiene_un_limite_mas_estricto(hacer_cliente: Callable[..., TestClient]) -> None:
    c = hacer_cliente(rate_limit_per_minute=1000, pair_limit_per_minute=2)
    cuerpo = {"token_registro": "x", "nombre_dispositivo": "P"}

    codigos = [c.post("/v1/pair", json=cuerpo).status_code for _ in range(3)]

    assert codigos == [401, 401, 429]
    assert c.get("/v1/me").status_code == 401  # el resto de rutas no se ve afectado
