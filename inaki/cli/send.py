"""Comando ``send``: envía texto o media a un canal externo sin pasar por el LLM."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import typer

from inaki.cli import _common


def send(
    ctx: typer.Context,
    destination: str = typer.Argument(
        ...,
        metavar="CHANNEL:CHAT_ID",
        help="Destino en formato 'canal:chat_id' (ej. telegram:4879536 o telegram:-1001234567890).",
    ),
    text: Optional[str] = typer.Option(
        None,
        "--text",
        help="Texto a enviar. Mutex con --photo, --audio, --video, --file, --album.",
    ),
    photo: Optional[Path] = typer.Option(
        None,
        "--photo",
        help="Path a imagen. Mutex con el resto de flags de contenido.",
    ),
    audio: Optional[Path] = typer.Option(
        None,
        "--audio",
        help="Path a audio. Mutex con el resto de flags de contenido.",
    ),
    video: Optional[Path] = typer.Option(
        None,
        "--video",
        help="Path a video. Mutex con el resto de flags de contenido.",
    ),
    file_: Optional[Path] = typer.Option(
        None,
        "--file",
        metavar="PATH",
        help="Path a archivo genérico. Mutex con el resto de flags de contenido.",
    ),
    album: list[Path] = typer.Option(
        [],
        "--album",
        help="Path a imagen del álbum (repetible). Mutex con el resto de flags de contenido.",
    ),
    caption: Optional[str] = typer.Option(
        None,
        "--caption",
        help="Descripción adjunta a media. No válido con --text.",
    ),
    agent: Optional[str] = typer.Option(
        None,
        "--agent",
        metavar="AGENT_ID",
        help="ID del agente desde el que se envía (default: agente por defecto del global).",
    ),
) -> None:
    """Envía un mensaje o archivo a un canal externo sin pasar por el LLM."""
    # --- Parsear destination ------------------------------------------------
    if ":" not in destination:
        print(
            f"Error: destino malformado '{destination}'. "
            "Formato esperado: CANAL:CHAT_ID (ej. telegram:4879536).",
            file=sys.stderr,
        )
        raise typer.Exit(code=2)

    channel, chat_id = destination.split(":", 1)
    if not channel or not chat_id:
        print(
            f"Error: destino malformado '{destination}'. "
            "Tanto el canal como el chat_id deben ser no vacíos (ej. telegram:4879536).",
            file=sys.stderr,
        )
        raise typer.Exit(code=2)

    # --- Validar flags de contenido (mutex, exactamente 1) -------------------
    content_flags = {
        "text": text,
        "photo": photo,
        "audio": audio,
        "video": video,
        "file": file_,
        "album": album if album else None,
    }
    active_flags = [name for name, val in content_flags.items() if val is not None]

    if len(active_flags) == 0:
        print(
            "Error: especificá uno de: --text, --photo, --audio, --video, --file, --album.",
            file=sys.stderr,
        )
        raise typer.Exit(code=2)

    if len(active_flags) > 1:
        print(
            f"Error: --{active_flags[0]} y --{active_flags[1]} son mutuamente excluyentes. "
            "Usá solo uno a la vez.",
            file=sys.stderr,
        )
        raise typer.Exit(code=2)

    active_type = active_flags[0]

    # --- Validar --caption no combinado con --text ---------------------------
    if caption is not None and active_type == "text":
        print(
            "Error: --caption no es válido junto a --text. "
            "Usá --caption solo con media (--photo, --audio, --video, --file, --album).",
            file=sys.stderr,
        )
        raise typer.Exit(code=2)

    # --- Setup común --------------------------------------------------------
    remote_url: Optional[str] = ctx.obj.get("remote_url") if ctx.obj else None
    remote_key: Optional[str] = ctx.obj.get("remote_key") if ctx.obj else None
    config_dir, _ = _common.resolve_dirs()

    # --- Validar paths locales (solo si no es daemon remoto) -----------------
    is_remote = bool(remote_url)
    paths_to_validate: list[Path] = []
    if active_type == "photo" and photo:
        paths_to_validate = [photo]
    elif active_type == "audio" and audio:
        paths_to_validate = [audio]
    elif active_type == "video" and video:
        paths_to_validate = [video]
    elif active_type == "file" and file_:
        paths_to_validate = [file_]
    elif active_type == "album":
        paths_to_validate = list(album)

    if paths_to_validate:
        if is_remote:
            print(
                "Advertencia: operando contra daemon remoto — paths no validados localmente.",
                file=sys.stderr,
            )
        else:
            for path in paths_to_validate:
                if not path.exists() or not path.is_file():
                    print(
                        f"Error: el archivo '{path}' no existe o no es un archivo válido.",
                        file=sys.stderr,
                    )
                    raise typer.Exit(code=2)

    # --- Conectar al daemon -------------------------------------------------
    client, global_config = _common.build_daemon_client(config_dir, remote_url, remote_key)
    _common.require_daemon(client)
    agent_id = agent or global_config.app.default_agent

    # --- Construir parámetros de envío --------------------------------------
    kind = active_type
    kwargs: dict[str, Any] = {}

    if kind == "text":
        kwargs["text"] = text
    elif kind == "photo":
        kwargs["sources"] = [str(photo)]
        if caption is not None:
            kwargs["caption"] = caption
    elif kind == "audio":
        kwargs["sources"] = [str(audio)]
        if caption is not None:
            kwargs["caption"] = caption
    elif kind == "video":
        kwargs["sources"] = [str(video)]
        if caption is not None:
            kwargs["caption"] = caption
    elif kind == "file":
        kwargs["sources"] = [str(file_)]
        if caption is not None:
            kwargs["caption"] = caption
    elif kind == "album":
        kwargs["sources"] = [str(p) for p in album]
        if caption is not None:
            kwargs["caption"] = caption

    _common.handle_daemon_errors(
        lambda: client.send_message_via(agent_id, channel, chat_id, kind, **kwargs)
    )
    print(f"✓ enviado a {channel}:{chat_id} ({kind})")
