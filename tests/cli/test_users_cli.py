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


def test_add_operator_with_daemon_stopped(runner: CliRunner, home: Path) -> None:
    # Ningún daemon: cualquier intento de hablar con él explota.
    with patch(
        "inaki.cli._common.build_daemon_client", side_effect=AssertionError("usó el daemon")
    ):
        result = _users(runner, home, "add", "alberto", "--operator")

    assert result.exit_code == 0, result.output
    assert _TOKEN_RE.search(result.output)
    out = _users(runner, home, "show", "alberto")
    assert out.exit_code == 0, out.output
    assert "operator" in out.output


def test_add_duplicate_clear_error(runner: CliRunner, home: Path) -> None:
    assert _users(runner, home, "add", "alberto").exit_code == 0

    result = _users(runner, home, "add", "alberto")

    assert result.exit_code != 0
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "alberto" in result.output


def test_add_invalid_slug_clear_error(runner: CliRunner, home: Path) -> None:
    result = _users(runner, home, "add", "Al Berto")

    assert result.exit_code != 0
    assert "Slug de usuario inválido" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_nonexistent_user_clear_error(runner: CliRunner, home: Path) -> None:
    result = _users(runner, home, "show", "nadie")

    assert result.exit_code != 0
    assert "No existe el usuario 'nadie'" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_token_is_printed(runner: CliRunner, home: Path) -> None:
    _users(runner, home, "add", "ana")

    result = _users(runner, home, "token", "ana")

    assert result.exit_code == 0, result.output
    assert _TOKEN_RE.search(result.output)


def test_token_goes_to_no_log(
    runner: CliRunner, home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    result = _users(runner, home, "add", "ana")
    token = _TOKEN_RE.search(result.output)
    assert token is not None

    assert token.group(0) not in caplog.text


def test_revoke_cli_then_resolve_none(runner: CliRunner, home: Path) -> None:
    """Misma DB: lo que el CLI revoca, el gate del daemon deja de resolverlo."""
    assert _users(runner, home, "add", "alberto").exit_code == 0

    async def _link_and_resolve():
        from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
        from inaki.identity.rate_limit import RedemptionLimiter
        from inaki.identity.use_cases.identify import IdentifyUseCase

        cfg = load_global_config(home / "config")[0].identity
        manage = build_identity_cli(cfg)
        store = SqliteIdentityStore(manage._settings)
        gate = IdentifyUseCase(
            store=store,
            limiter=RedemptionLimiter(max_failed=5, window=timedelta(hours=1)),
            relabeler=AsyncMock(),
            delivery=AsyncMock(),
        )
        token = await manage.token("alberto")
        await gate.redeem(token.display(), "telegram", "42", "alberto", agent_id="general")
        before = await gate.resolver("telegram", "42")
        return gate, before

    gate, before = asyncio.run(_link_and_resolve())
    assert before is not None

    result = _users(runner, home, "revoke", "alberto")

    assert result.exit_code == 0, result.output
    assert asyncio.run(gate.resolver("telegram", "42")) is None


def test_remove_cli_frees_the_id(runner: CliRunner, home: Path) -> None:
    assert _users(runner, home, "add", "alberto").exit_code == 0
    assert _users(runner, home, "revoke", "alberto").exit_code == 0

    result = _users(runner, home, "remove", "alberto", "--yes")

    assert result.exit_code == 0, result.output
    assert "alberto: borrado." in result.output
    assert _users(runner, home, "show", "alberto").exit_code == 1
    assert _users(runner, home, "add", "alberto").exit_code == 0


def test_remove_cli_asks_confirmation(runner: CliRunner, home: Path) -> None:
    assert _users(runner, home, "add", "alberto").exit_code == 0

    result = runner.invoke(app, ["--home", str(home), "users", "remove", "alberto"], input="n\n")

    assert result.exit_code == 1
    assert _users(runner, home, "show", "alberto").exit_code == 0


def test_remove_cli_nonexistent_fails(runner: CliRunner, home: Path) -> None:
    result = _users(runner, home, "remove", "nadie", "--yes")

    assert result.exit_code == 1
    assert "No existe el usuario 'nadie'" in result.output


def test_cli_does_not_relabel(runner: CliRunner, home: Path) -> None:
    """Ni reetiqueta ni avisa: las operaciones del CLI solo tocan identity.db."""
    with (
        patch(
            "inaki.identity.use_cases.relabel.RelabelLinkUseCase.execute",
            new=AsyncMock(side_effect=AssertionError("reetiquetó")),
        ),
        patch(
            "inaki.identity.adapters.delivery_by_channel.ChannelDelivery.send",
            new=AsyncMock(side_effect=AssertionError("avisó")),
        ),
    ):
        for args in (
            ("add", "alberto", "--operator"),
            ("token", "alberto"),
            ("rename", "alberto", "Alberto"),
            ("role", "alberto", "guest"),
            ("agents", "alberto", "general,dev"),
            ("revoke", "alberto"),
        ):
            result = _users(runner, home, *args)
            assert result.exit_code == 0, (args, result.output)


def test_list_links_unlink_role_agents_rename(runner: CliRunner, home: Path) -> None:
    _users(runner, home, "add", "ana", "--agents", "general,dev")

    assert "ana" in _users(runner, home, "list").output
    assert _users(runner, home, "role", "ana", "operator").exit_code == 0
    assert "operator" in _users(runner, home, "show", "ana").output
    assert _users(runner, home, "rename", "ana", "Ana Pérez").exit_code == 0
    assert "Ana Pérez" in _users(runner, home, "show", "ana").output
    assert _users(runner, home, "agents", "ana", "todos").exit_code == 0
    assert _users(runner, home, "links", "ana").exit_code == 0
    without_link = _users(runner, home, "unlink", "telegram", "999")
    assert without_link.exit_code != 0
    assert "telegram" in without_link.output


# --- QR de emparejamiento con pin TLS (tls-pin-contract) ---------------------------


def _channel_cert(home: Path):
    from inaki.channels.gateway.tls import ensure_certificate, load_certificate

    ensure_certificate(home / "data" / "gateway_tls")
    return load_certificate(home / "data" / "gateway_tls")


def _captured_qr(runner: CliRunner, home: Path, *args: str) -> tuple[list[str], str]:
    captured: list[str] = []
    with patch("inaki.cli.users.print_qr", side_effect=captured.append):
        result = _users(runner, home, *args)
    assert result.exit_code == 0, result.output
    return captured, result.output


@pytest.mark.parametrize("command", ["add", "token"])
def test_qr_with_certificate_carries_token_and_pin_and_prints_fingerprint(
    runner: CliRunner, home: Path, command: str
) -> None:
    from inaki.channels.gateway.tls import cert_fingerprint, pin

    cert = _channel_cert(home)
    if command == "token":
        assert _users(runner, home, "add", "ana").exit_code == 0

    captured, output = _captured_qr(runner, home, command, "ana", "--qr")

    token = _TOKEN_RE.search(output)
    assert token, output
    assert captured == [f"inaki://pair?token={token.group(0)}&pin={pin(cert)}"]
    assert cert_fingerprint(cert) in output


def test_qr_without_certificate_carries_bare_token(runner: CliRunner, home: Path) -> None:
    captured, output = _captured_qr(runner, home, "add", "ana", "--qr")

    token = _TOKEN_RE.search(output)
    assert token, output
    assert captured == [token.group(0)]
    assert "Huella" not in output


def test_without_qr_draws_no_qr(runner: CliRunner, home: Path) -> None:
    _channel_cert(home)
    captured, _ = _captured_qr(runner, home, "add", "ana")
    assert captured == []


def test_gateway_fingerprint_prints_only_fingerprint(runner: CliRunner, home: Path) -> None:
    from inaki.channels.gateway.tls import cert_fingerprint

    cert = _channel_cert(home)
    result = runner.invoke(app, ["--home", str(home), "gateway", "fingerprint"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == cert_fingerprint(cert)


def test_gateway_fingerprint_without_certificate_fails_clearly(
    runner: CliRunner, home: Path
) -> None:
    result = runner.invoke(app, ["--home", str(home), "gateway", "fingerprint"])

    assert result.exit_code == 1
    assert "certificado" in result.output


def test_print_qr_draws_something_in_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    from inaki.cli.users import print_qr

    print_qr("inaki://pair?token=ABCD-EFGH&pin=x")
    assert len(capsys.readouterr().out.splitlines()) > 10


def test_print_qr_paints_explicit_colors_regardless_of_theme(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Oscuro = fondo negro y claro = fondo blanco, en cualquier tema de terminal."""
    import re

    import segno

    from inaki.cli.users import print_qr

    text = "inaki://pair?token=ABCD-EFGH&pin=x"
    print_qr(text)
    output = capsys.readouterr().out

    assert "\x1b[7m" not in output and "\x1b[49m" not in output
    assert not any(c in output for c in "▀▄█")
    expected = [
        ["40" if bit else "107" for bit in row]
        for row in segno.make(text, error="m").matrix_iter(border=4)
    ]
    drawn = [
        [
            code
            for code, spaces in re.findall(r"\x1b\[(\d+)m((?:  )+)\x1b\[0m", line)
            for _ in range(len(spaces) // 2)
        ]
        for line in output.splitlines()
    ]
    assert drawn == expected


@pytest.mark.parametrize("command", ["add", "token"])
def test_without_qr_still_prints_fingerprint(runner: CliRunner, home: Path, command: str) -> None:
    """Sin --qr el token se teclea a mano y la app pide comparar la huella: tiene que verse."""
    from inaki.channels.gateway.tls import cert_fingerprint

    cert = _channel_cert(home)
    if command == "token":
        assert _users(runner, home, "add", "ana").exit_code == 0

    captured, output = _captured_qr(runner, home, command, "ana")

    assert captured == []
    assert f"Huella del servidor: {cert_fingerprint(cert)}" in output


def test_without_certificate_prints_no_fingerprint(runner: CliRunner, home: Path) -> None:
    _, output = _captured_qr(runner, home, "add", "ana")
    assert "Huella" not in output
