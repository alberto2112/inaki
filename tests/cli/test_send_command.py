"""Tests para el comando `send` en inaki/cli.py.

Cubre:
  - --text happy path
  - --photo con archivo existente (usa tmp_path)
  - --album con N fotos
  - --caption con media OK
  - --caption con --text rechazado (exit 2)
  - destination malformado → exit 2
  - múltiples flags de contenido (mutex) → exit 2
  - sin flags de contenido → exit 2
  - path no existe → exit 2 (sin --remote)
  - con --remote activo, path no existente NO rechaza localmente (warning + continúa)
  - IDs negativos en chat_id
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_client() -> MagicMock:
    """DaemonClient mock para tests de send."""
    client = MagicMock()
    client.health.return_value = True
    client.send_message_via.return_value = {
        "sent": True,
        "channel": "telegram",
        "chat_id": "4879536",
        "kind": "text",
    }
    return client


def _invoke_send(
    args: list[str],
    mock_client: MagicMock | None = None,
    remote_url: str | None = None,
) -> tuple:
    """Helper: invoca `inaki send` con args dados.

    Si remote_url se pasa, simula el flag --remote inyectando en ctx.obj.
    Retorna (result, client).
    """
    from inaki.cli import app

    runner = CliRunner()
    client = mock_client or _make_mock_client()
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "dev"

    full_args = []
    if remote_url:
        full_args += ["--remote", remote_url]
    full_args += ["send"] + args

    with patch("inaki.cli._common.build_daemon_client", return_value=(client, mock_global_config)):
        result = runner.invoke(app, full_args)
    return result, client


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_send_text_happy() -> None:
    """--text envía con kind=text y exit 0."""
    result, client = _invoke_send(["telegram:4879536", "--text", "Hola mundo"])

    assert result.exit_code == 0, result.output
    assert "enviado" in result.output
    client.send_message_via.assert_called_once()
    _, channel, chat_id, kind = client.send_message_via.call_args[0]
    assert channel == "telegram"
    assert chat_id == "4879536"
    assert kind == "text"
    kwargs = client.send_message_via.call_args[1]
    assert kwargs["text"] == "Hola mundo"


def test_send_photo_existing_file(tmp_path: Path) -> None:
    """--photo con archivo existente envía con kind=photo."""
    photo = tmp_path / "foto.jpg"
    photo.write_bytes(b"\xff\xd8\xff")  # bytes mínimos JPEG

    result, client = _invoke_send(["telegram:4879536", "--photo", str(photo)])

    assert result.exit_code == 0, result.output
    _, _, _, kind = client.send_message_via.call_args[0]
    assert kind == "photo"
    kwargs = client.send_message_via.call_args[1]
    assert str(photo) in kwargs["sources"]


def test_send_photo_with_caption(tmp_path: Path) -> None:
    """--photo + --caption envía caption en kwargs."""
    photo = tmp_path / "foto.jpg"
    photo.write_bytes(b"\xff\xd8\xff")

    result, client = _invoke_send(
        ["telegram:4879536", "--photo", str(photo), "--caption", "Mirá esto"]
    )

    assert result.exit_code == 0, result.output
    kwargs = client.send_message_via.call_args[1]
    assert kwargs["caption"] == "Mirá esto"


def test_send_audio(tmp_path: Path) -> None:
    """--audio envía con kind=audio."""
    hint = tmp_path / "audio.mp3"
    hint.write_bytes(b"ID3")

    result, client = _invoke_send(["telegram:4879536", "--audio", str(hint)])

    assert result.exit_code == 0, result.output
    _, _, _, kind = client.send_message_via.call_args[0]
    assert kind == "audio"


def test_send_video(tmp_path: Path) -> None:
    """--video envía con kind=video."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftyp")

    result, client = _invoke_send(["telegram:4879536", "--video", str(clip)])

    assert result.exit_code == 0, result.output
    _, _, _, kind = client.send_message_via.call_args[0]
    assert kind == "video"


def test_send_file(tmp_path: Path) -> None:
    """--file envía con kind=file."""
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF-1.4")

    result, client = _invoke_send(["telegram:4879536", "--file", str(doc)])

    assert result.exit_code == 0, result.output
    _, _, _, kind = client.send_message_via.call_args[0]
    assert kind == "file"


def test_send_album_multiple_photos(tmp_path: Path) -> None:
    """--album con N fotos envía kind=album con sources de todos los paths."""
    photo1 = tmp_path / "a.jpg"
    photo2 = tmp_path / "b.jpg"
    photo3 = tmp_path / "c.jpg"
    for f in [photo1, photo2, photo3]:
        f.write_bytes(b"\xff\xd8\xff")

    result, client = _invoke_send(
        [
            "telegram:4879536",
            "--album",
            str(photo1),
            "--album",
            str(photo2),
            "--album",
            str(photo3),
        ]
    )

    assert result.exit_code == 0, result.output
    _, _, _, kind = client.send_message_via.call_args[0]
    assert kind == "album"
    kwargs = client.send_message_via.call_args[1]
    assert len(kwargs["sources"]) == 3


def test_send_album_with_caption(tmp_path: Path) -> None:
    """--album + --caption propaga el caption."""
    photo = tmp_path / "img.jpg"
    photo.write_bytes(b"\xff\xd8\xff")

    result, client = _invoke_send(
        ["telegram:4879536", "--album", str(photo), "--caption", "Mis fotos"]
    )

    assert result.exit_code == 0, result.output
    kwargs = client.send_message_via.call_args[1]
    assert kwargs["caption"] == "Mis fotos"


# ---------------------------------------------------------------------------
# IDs negativos en chat_id
# ---------------------------------------------------------------------------


def test_send_negative_chat_id() -> None:
    """IDs negativos (grupos de Telegram) deben parsearse correctamente."""
    result, client = _invoke_send(["telegram:-1001234567890", "--text", "Grupo"])

    assert result.exit_code == 0, result.output
    _, _, chat_id, _ = client.send_message_via.call_args[0]
    assert chat_id == "-1001234567890"


def test_send_channel_with_colon_in_chat_id() -> None:
    """El split se hace por el PRIMER ':' — chat_id puede no tener ':'."""
    result, client = _invoke_send(["telegram:4879536", "--text", "Hola"])

    assert result.exit_code == 0, result.output
    _, channel, chat_id, _ = client.send_message_via.call_args[0]
    assert channel == "telegram"
    assert chat_id == "4879536"


# ---------------------------------------------------------------------------
# Errores de validación de destination
# ---------------------------------------------------------------------------


def test_send_destination_without_colon_is_error() -> None:
    """Destination sin ':' → exit 2 con mensaje claro."""
    result, _ = _invoke_send(["telegram4879536", "--text", "Hola"])

    assert result.exit_code == 2


def test_send_destination_empty_channel_is_error() -> None:
    """Destination con canal vacío ':4879536' → exit 2."""
    result, _ = _invoke_send([":4879536", "--text", "Hola"])

    assert result.exit_code == 2


def test_send_destination_empty_chat_id_is_error() -> None:
    """Destination con chat_id vacío 'telegram:' → exit 2."""
    result, _ = _invoke_send(["telegram:", "--text", "Hola"])

    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Errores de validación de flags de contenido
# ---------------------------------------------------------------------------


def test_send_without_content_flags_is_error() -> None:
    """Sin ningún flag de contenido → exit 2."""
    result, _ = _invoke_send(["telegram:4879536"])

    assert result.exit_code == 2


def test_send_text_and_photo_together_is_error(tmp_path: Path) -> None:
    """--text y --photo son mutuamente excluyentes → exit 2."""
    photo = tmp_path / "foto.jpg"
    photo.write_bytes(b"\xff\xd8\xff")

    result, _ = _invoke_send(["telegram:4879536", "--text", "Hola", "--photo", str(photo)])

    assert result.exit_code == 2


def test_send_caption_with_text_is_error() -> None:
    """--caption no es válido con --text → exit 2."""
    result, _ = _invoke_send(["telegram:4879536", "--text", "Hola", "--caption", "pie de foto"])

    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Validación de existencia de paths locales
# ---------------------------------------------------------------------------


def test_send_photo_nonexistent_path_without_remote_is_error() -> None:
    """Sin --remote, un path que no existe → exit 2 (feedback inmediato)."""
    result, _ = _invoke_send(
        ["telegram:4879536", "--photo", "/tmp/inaki_test_no_existe_abc123.jpg"]
    )

    assert result.exit_code == 2


def test_send_photo_nonexistent_path_with_remote_does_not_reject() -> None:
    """Con --remote, path inexistente NO causa exit 2 (daemon remoto valida)."""
    # El daemon remoto fallará pero el cliente local no debe rechazar
    result, client = _invoke_send(
        ["telegram:4879536", "--photo", "/tmp/inaki_test_no_existe_abc123.jpg"],
        remote_url="http://raspi.local:6497",
    )

    # No debe ser exit 2 por validación local — puede ser 0 (mock acepta la call)
    assert result.exit_code != 2


def test_send_photo_nonexistent_path_with_remote_prints_warning() -> None:
    """Con --remote, se imprime advertencia de que los paths no se validan localmente."""
    runner = CliRunner()
    mock_client = _make_mock_client()
    mock_global_config = MagicMock()
    mock_global_config.app.default_agent = "dev"

    from inaki.cli import app

    with patch(
        "inaki.cli._common.build_daemon_client", return_value=(mock_client, mock_global_config)
    ):
        result = runner.invoke(
            app,
            [
                "--remote",
                "http://raspi.local:6497",
                "send",
                "telegram:4879536",
                "--photo",
                "/tmp/no_existe.jpg",
            ],
        )

    # La advertencia va al output mezclado (typer mezcla stdout+stderr)
    assert "remoto" in result.output.lower() or "remote" in result.output.lower()


def test_send_album_nonexistent_path_without_remote_is_error(tmp_path: Path) -> None:
    """En album sin --remote, si algún path no existe → exit 2."""
    real_photo = tmp_path / "real.jpg"
    real_photo.write_bytes(b"\xff\xd8\xff")

    result, _ = _invoke_send(
        [
            "telegram:4879536",
            "--album",
            str(real_photo),
            "--album",
            "/tmp/inaki_test_no_existe_abc123.jpg",
        ]
    )

    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Agente custom
# ---------------------------------------------------------------------------


def test_send_agent_custom() -> None:
    """--agent pasa el agent_id correcto al DaemonClient."""
    result, client = _invoke_send(["telegram:4879536", "--text", "Hola", "--agent", "anacleto"])

    assert result.exit_code == 0, result.output
    agent_used = client.send_message_via.call_args[0][0]
    assert agent_used == "anacleto"


def test_send_output_without_broadcasted_shows_no_tag() -> None:
    """Si broadcasted=False (o ausente), el output NO incluye [broadcast]."""
    result, _ = _invoke_send(["telegram:4879536", "--text", "Hola"])

    assert result.exit_code == 0, result.output
    assert "[broadcast]" not in result.output
