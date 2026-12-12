"""Descarga del modelo local de embeddings (``multilingual-e5-small`` en ONNX).

Es una capacidad del módulo embedding, no del CLI: ``inaki init`` la invoca y
le pasa un callback de progreso; acá no hay Rich ni Typer. Los ficheros son
los DOS que ``E5OnnxProvider`` espera en ``embedding.model_dirname``:
``model.onnx`` y ``tokenizer.json``.

Idempotente: un fichero ya presente no se vuelve a bajar. La descarga va a un
``.part`` y se renombra al terminar, así un corte a mitad no deja un modelo a
medias que el provider intente cargar.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

E5_MODEL_REPO = "intfloat/multilingual-e5-small"
_BASE = f"https://huggingface.co/{E5_MODEL_REPO}/resolve/main"

# (nombre local, path en el repo de HuggingFace)
E5_MODEL_FILES: tuple[tuple[str, str], ...] = (
    ("model.onnx", "onnx/model.onnx"),
    ("tokenizer.json", "tokenizer.json"),
)

# Lo que informa HuggingFace hoy (fp32). Solo para mostrar antes de confirmar.
APPROX_SIZE_MB = 470

Progress = Callable[[str, int, int | None], None]
"""``(fichero, bytes_recibidos, bytes_totales_o_None)`` — lo llama la descarga por chunk."""


def e5_model_complete(dest: Path) -> bool:
    return all((dest / name).exists() for name, _ in E5_MODEL_FILES)


def download_e5_model(
    dest: Path,
    *,
    progress: Progress | None = None,
    client: httpx.Client | None = None,
) -> list[Path]:
    """Baja a ``dest`` los ficheros que falten. Devuelve los que descargó.

    Propaga ``httpx.HTTPError`` (red, 4xx/5xx): quien llama decide qué decirle
    al operador. ``client`` es inyectable para tests.
    """
    dest.mkdir(parents=True, exist_ok=True)
    own = client is None
    cli = client or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(60.0, read=300.0))
    downloaded: list[Path] = []
    try:
        for name, remote in E5_MODEL_FILES:
            target = dest / name
            if target.exists():
                logger.info("Modelo e5: %s ya existe, se omite", target)
                continue
            _download_one(cli, f"{_BASE}/{remote}", target, name, progress)
            downloaded.append(target)
    finally:
        if own:
            cli.close()
    return downloaded


def _download_one(
    cli: httpx.Client, url: str, target: Path, name: str, progress: Progress | None
) -> None:
    partial = target.with_suffix(target.suffix + ".part")
    with cli.stream("GET", url) as resp:
        resp.raise_for_status()
        total_hdr = resp.headers.get("content-length")
        total = int(total_hdr) if total_hdr else None
        received = 0
        with partial.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=1 << 20):
                fh.write(chunk)
                received += len(chunk)
                if progress is not None:
                    progress(name, received, total)
    partial.replace(target)
    logger.info("Modelo e5: descargado %s (%d bytes)", target, received)
