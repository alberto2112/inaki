"""Miniaturas de imágenes para la biblioteca (``GET /v1/files/{file_id}/thumb``).

Se generan con Pillow al primer pedido y quedan en disco, en
``<directorio de gateway.db>/gateway_thumbs/<sha256>.jpg``: la clave es el contenido (un
``file_id`` nunca cambia de bytes), así que la miniatura no caduca. Cuelga de ``app.data_dir`` y
no del workspace de un agente: es un dato derivado del canal (global), no un fichero del agente.
Se borra junto con el último fichero que la referencia (``SqliteFiles``).
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

THUMB_SIDE = 320
"""Lado mayor, en píxeles, de una miniatura (una imagen más chica no se agranda)."""
THUMB_QUALITY = 82
MAX_SOURCE_PIXELS = 50_000_000
"""Una imagen con más píxeles que esto no se decodifica: en una Pi de 4 GB un PNG enorme
descomprimido sería la muerte del proceso. Sin miniatura, la app muestra un icono."""

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_WHITE = (255, 255, 255)


def thumbnail_path(directory: Path, sha256: str) -> Path | None:
    """Dónde vive la miniatura del contenido ``sha256``; ``None`` si no es un hash válido.

    El hash sale de la base de datos y se vuelve nombre de fichero: una fila corrupta no puede
    sacar la ruta del directorio.
    """
    if not _SHA256.match(sha256):
        return None
    return directory / f"{sha256}.jpg"


def _flatten(image: Image.Image) -> Image.Image:
    """``RGB`` sin transparencia: JPEG no la tiene, así que se compone sobre blanco."""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        base = Image.new("RGB", rgba.size, _WHITE)
        base.paste(rgba, mask=rgba.getchannel("A"))
        return base
    return image.convert("RGB")


def _render(source: Path, target: Path) -> bool:
    with Image.open(source) as image:
        width, height = image.size
        if width <= 0 or height <= 0 or width * height > MAX_SOURCE_PIXELS:
            return False
        # Un JPEG se decodifica ya reducido (mucho más barato en una Pi).
        image.draft("RGB", (THUMB_SIDE * 2, THUMB_SIDE * 2))
        oriented = ImageOps.exif_transpose(image) or image
        oriented.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
        flat = _flatten(oriented)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".thumb-")
    try:
        with os.fdopen(fd, "wb") as output:
            flat.save(output, "JPEG", quality=THUMB_QUALITY, optimize=True)
        os.replace(temporary, target)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
    return True


def ensure_thumbnail(source: Path, directory: Path, sha256: str) -> Path | None:
    """La miniatura de ``origen`` (síncrono: corre en un hilo); la crea si no está.

    ``None`` si no hay miniatura posible: hash inválido, formato que Pillow no abre (SVG), fichero
    corrupto o demasiado grande. Nunca lanza: una miniatura es una cortesía para la app.
    """
    target = thumbnail_path(directory, sha256)
    if target is None:
        return None
    if target.is_file():
        return target
    try:
        return target if _render(source, target) else None
    except Exception as exc:  # noqa: BLE001 — Pillow lanza de todo según el formato roto
        logger.info("Gateway: no se pudo generar una miniatura (%s)", type(exc).__name__)
        return None


def remove_thumbnails(directory: Path, hashes: Iterable[str]) -> None:
    """Borra las miniaturas de estos contenidos (síncrono); las que no existen se ignoran."""
    for sha256 in hashes:
        target = thumbnail_path(directory, sha256)
        if target is None:
            continue
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Gateway: no se pudo borrar una miniatura (%s)", type(exc).__name__)
