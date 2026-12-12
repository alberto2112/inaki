"""Tests de ``inaki users`` — UID-7, UID-11, UID-12, UM-1, UM-4, CI-1, CI-13.

El CLI va directo contra ``identity.db`` (sin daemon): cada test aísla el home con
``--home`` sobre ``tmp_path`` y escribe un ``global.yaml`` mínimo.
"""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from inaki.cli import app
from inaki.config import load_global_config
from inaki.config.home import set_inaki_home
from inaki.identity.wiring import build_identity_cli

_TOKEN_RE = re.compile(r"\b[A-Z2-7]{4}-[A-Z2-7]{4}\b")


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Home aislado. ``--home`` fija el home global y ``INAKI_HOME``: se restauran al salir."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("INAKI_HOME", str(h))  # registra el restore del env
    yield h
    set_inaki_home(None)


def _users(runner: CliRunner, home: Path, *args: str):
    return runner.invoke(app, ["--home", str(home), "users", *args])


def test_add_operador_con_daemon_parado(runner: CliRunner, home: Path) -> None:
    # Ningún daemon: cualquier intento de hablar con él explota.
    with patch(
        "inaki.cli._common.build_daemon_client", side_effect=AssertionError("usó el daemon")
    ):
        result = _users(runner, home, "add", "alberto", "--operador")

    assert result.exit_code == 0, result.output
    assert _TOKEN_RE.search(result.output)
    out = _users(runner, home, "show", "alberto")
    assert out.exit_code == 0, out.output
    assert "operador" in out.output


def test_add_duplicado_error_claro(runner: CliRunner, home: Path) -> None:
    assert _users(runner, home, "add", "alberto").exit_code == 0

    result = _users(runner, home, "add", "alberto")

    assert result.exit_code != 0
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "alberto" in result.output


def test_add_slug_invalido_error_claro(runner: CliRunner, home: Path) -> None:
    result = _users(runner, home, "add", "Al Berto")

    assert result.exit_code != 0
    assert "Slug de usuario inválido" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_usuario_inexistente_error_claro(runner: CliRunner, home: Path) -> None:
    result = _users(runner, home, "show", "nadie")

    assert result.exit_code != 0
    assert "No existe el usuario 'nadie'" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_token_se_imprime(runner: CliRunner, home: Path) -> None:
    _users(runner, home, "add", "ana")

    result = _users(runner, home, "token", "ana")

    assert result.exit_code == 0, result.output
    assert _TOKEN_RE.search(result.output)


def test_token_no_va_a_ningun_log(
    runner: CliRunner, home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    result = _users(runner, home, "add", "ana")
    token = _TOKEN_RE.search(result.output)
    assert token is not None

    assert token.group(0) not in caplog.text


def test_revoke_cli_luego_resolver_none(runner: CliRunner, home: Path) -> None:
    """Misma DB: lo que el CLI revoca, el gate del daemon deja de resolverlo."""
    assert _users(runner, home, "add", "alberto").exit_code == 0

    async def _vincular_y_resolver():
        from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
        from inaki.identity.rate_limit import LimitadorDeCanjes
        from inaki.identity.use_cases.identificar import IdentificarUseCase

        cfg = load_global_config(home / "config")[0].identity
        manage = build_identity_cli(cfg)
        store = SqliteIdentityStore(manage._settings)
        gate = IdentificarUseCase(
            store=store,
            limitador=LimitadorDeCanjes(maximo_fallidos=5, ventana=timedelta(hours=1)),
            reetiquetador=AsyncMock(),
            entrega=AsyncMock(),
        )
        token = await manage.token("alberto")
        await gate.canjear(token.mostrar(), "telegram", "42", "alberto", agent_id="general")
        antes = await gate.resolver("telegram", "42")
        return gate, antes

    gate, antes = asyncio.run(_vincular_y_resolver())
    assert antes is not None

    result = _users(runner, home, "revoke", "alberto")

    assert result.exit_code == 0, result.output
    assert asyncio.run(gate.resolver("telegram", "42")) is None


def test_remove_cli_libera_el_id(runner: CliRunner, home: Path) -> None:
    assert _users(runner, home, "add", "alberto").exit_code == 0
    assert _users(runner, home, "revoke", "alberto").exit_code == 0

    result = _users(runner, home, "remove", "alberto", "--yes")

    assert result.exit_code == 0, result.output
    assert "alberto: borrado." in result.output
    assert _users(runner, home, "show", "alberto").exit_code == 1
    assert _users(runner, home, "add", "alberto").exit_code == 0


def test_remove_cli_pide_confirmacion(runner: CliRunner, home: Path) -> None:
    assert _users(runner, home, "add", "alberto").exit_code == 0

    result = runner.invoke(app, ["--home", str(home), "users", "remove", "alberto"], input="n\n")

    assert result.exit_code == 1
    assert _users(runner, home, "show", "alberto").exit_code == 0


def test_remove_cli_inexistente_falla(runner: CliRunner, home: Path) -> None:
    result = _users(runner, home, "remove", "nadie", "--yes")

    assert result.exit_code == 1
    assert "No existe el usuario 'nadie'" in result.output


def test_cli_no_reetiqueta(runner: CliRunner, home: Path) -> None:
    """Ni reetiqueta ni avisa: las operaciones del CLI solo tocan identity.db."""
    with (
        patch(
            "inaki.identity.use_cases.reetiquetar.ReetiquetarVinculoUseCase.execute",
            new=AsyncMock(side_effect=AssertionError("reetiquetó")),
        ),
        patch(
            "inaki.identity.adapters.entrega_por_canal.EntregaPorCanal.enviar",
            new=AsyncMock(side_effect=AssertionError("avisó")),
        ),
    ):
        for args in (
            ("add", "alberto", "--operador"),
            ("token", "alberto"),
            ("rename", "alberto", "Alberto"),
            ("role", "alberto", "invitado"),
            ("agents", "alberto", "general,dev"),
            ("revoke", "alberto"),
        ):
            result = _users(runner, home, *args)
            assert result.exit_code == 0, (args, result.output)


def test_list_links_unlink_role_agents_rename(runner: CliRunner, home: Path) -> None:
    _users(runner, home, "add", "ana", "--agents", "general,dev")

    assert "ana" in _users(runner, home, "list").output
    assert _users(runner, home, "role", "ana", "operador").exit_code == 0
    assert "operador" in _users(runner, home, "show", "ana").output
    assert _users(runner, home, "rename", "ana", "Ana Pérez").exit_code == 0
    assert "Ana Pérez" in _users(runner, home, "show", "ana").output
    assert _users(runner, home, "agents", "ana", "todos").exit_code == 0
    assert _users(runner, home, "links", "ana").exit_code == 0
    sin_vinculo = _users(runner, home, "unlink", "telegram", "999")
    assert sin_vinculo.exit_code != 0
    assert "telegram" in sin_vinculo.output


# --- QR de emparejamiento con pin TLS (tls-pin-contract) ---------------------------


def _cert_del_canal(home: Path):
    from inaki.channels.gateway.tls import asegurar_certificado, cargar_certificado

    asegurar_certificado(home / "data" / "gateway_tls")
    return cargar_certificado(home / "data" / "gateway_tls")


def _qr_capturado(runner: CliRunner, home: Path, *args: str) -> tuple[list[str], str]:
    capturados: list[str] = []
    with patch("inaki.cli.users.imprimir_qr", side_effect=capturados.append):
        result = _users(runner, home, *args)
    assert result.exit_code == 0, result.output
    return capturados, result.output


@pytest.mark.parametrize("comando", ["add", "token"])
def test_qr_con_certificado_lleva_token_y_pin_e_imprime_la_huella(
    runner: CliRunner, home: Path, comando: str
) -> None:
    from inaki.channels.gateway.tls import huella, pin

    cert = _cert_del_canal(home)
    if comando == "token":
        assert _users(runner, home, "add", "ana").exit_code == 0

    capturados, salida = _qr_capturado(runner, home, comando, "ana", "--qr")

    token = _TOKEN_RE.search(salida)
    assert token, salida
    assert capturados == [f"inaki://pair?token={token.group(0)}&pin={pin(cert)}"]
    assert huella(cert) in salida


def test_qr_sin_certificado_lleva_el_token_pelado(runner: CliRunner, home: Path) -> None:
    capturados, salida = _qr_capturado(runner, home, "add", "ana", "--qr")

    token = _TOKEN_RE.search(salida)
    assert token, salida
    assert capturados == [token.group(0)]
    assert "Huella" not in salida


def test_sin_qr_no_dibuja_qr(runner: CliRunner, home: Path) -> None:
    _cert_del_canal(home)
    capturados, _ = _qr_capturado(runner, home, "add", "ana")
    assert capturados == []


def test_gateway_fingerprint_imprime_solo_la_huella(runner: CliRunner, home: Path) -> None:
    from inaki.channels.gateway.tls import huella

    cert = _cert_del_canal(home)
    result = runner.invoke(app, ["--home", str(home), "gateway", "fingerprint"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == huella(cert)


def test_gateway_fingerprint_sin_certificado_falla_claro(runner: CliRunner, home: Path) -> None:
    result = runner.invoke(app, ["--home", str(home), "gateway", "fingerprint"])

    assert result.exit_code == 1
    assert "certificado" in result.output


def test_imprimir_qr_dibuja_algo_en_la_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    from inaki.cli.users import imprimir_qr

    imprimir_qr("inaki://pair?token=ABCD-EFGH&pin=x")
    assert len(capsys.readouterr().out.splitlines()) > 10


def test_imprimir_qr_pinta_colores_explicitos_sin_depender_del_tema(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Oscuro = fondo negro y claro = fondo blanco, en cualquier tema de terminal."""
    import re

    import segno

    from inaki.cli.users import imprimir_qr

    texto = "inaki://pair?token=ABCD-EFGH&pin=x"
    imprimir_qr(texto)
    salida = capsys.readouterr().out

    assert "\x1b[7m" not in salida and "\x1b[49m" not in salida
    assert not any(c in salida for c in "▀▄█")
    esperado = [
        ["40" if bit else "107" for bit in fila]
        for fila in segno.make(texto, error="m").matrix_iter(border=4)
    ]
    dibujado = [
        [
            codigo
            for codigo, espacios in re.findall(r"\x1b\[(\d+)m((?:  )+)\x1b\[0m", linea)
            for _ in range(len(espacios) // 2)
        ]
        for linea in salida.splitlines()
    ]
    assert dibujado == esperado
