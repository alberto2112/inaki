"""Leer el cuerpo de ``POST /v1/sessions/{id}/messages``: JSON ``{texto}`` o ``multipart/form-data``.

El tope ``max_upload_mb`` se hace cumplir DOS veces: con ``Content-Length`` ANTES de leer
nada, y mientras se lee (un cliente puede mentir o mandar ``chunked``). Pasado el tope se
corta la lectura: ni la memoria ni el disco dependen de lo que el cliente declare.

Campos del multipart: ``texto`` (opcional), ``files`` / ``files[]`` (0..N) y ``voz`` (0..1).
Los dos formatos admiten además ``rebobinar_desde`` y ``client_message_id``.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from fastapi import Request
from starlette.datastructures import UploadFile
from python_multipart.exceptions import MultipartParseError
from starlette.formparsers import MultiPartException, MultiPartParser

from inaki.channels.gateway.errors import ErrorApi

MAX_TEXT = 20_000
"""Caracteres máximos de un mensaje: un tope sano, muy por encima de lo que se teclea."""
MAX_FILES = 10
"""Ficheros por mensaje (sin contar la voz)."""
JSON_MAX = 256 * 1024
"""Bytes máximos de un cuerpo JSON: es solo texto."""
_FILE_FIELDS = ("files", "files[]")
_CLIENT_MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
"""Un UUID entra de sobra; acotado porque se guarda con el mensaje y vuelve en cada evento."""
DATA_MAX = 4 * 1024 * 1024
"""Bytes máximos de la parte ``datos`` (el historial del turno efímero). El tope con motivo
explícito (422) lo pone el turno efímero; este solo evita que el parser lea sin límite."""


@dataclass(frozen=True)
class Upload:
    """Un fichero subido, ya en memoria (acotado por ``max_upload_mb``)."""

    name: str | None
    mime: str | None
    data: bytes


@dataclass
class Input:
    """Lo que trae un mensaje de la app."""

    text: str | None = None
    files: list[Upload] = field(default_factory=list)
    voice: Upload | None = None
    data: str | None = None
    """El JSON de la parte ``datos`` (solo en el turno efímero; el resto lo ignora)."""
    rewind_from: int | None = None
    """``rebobinar_desde``: id de fila del mensaje del usuario desde el que se borra todo."""
    client_message_id: str | None = None
    """El id que la app le puso al mensaje antes de enviarlo: un reenvío lleva el mismo."""


def _too_large(max_bytes: int) -> ErrorApi:
    return ErrorApi(
        413,
        "adjunto_demasiado_grande",
        f"El mensaje supera el máximo permitido ({max_bytes / (1024 * 1024):g} MB).",
    )


def _invalid(detail: str) -> ErrorApi:
    return ErrorApi(422, "solicitud_invalida", detail)


async def _bounded_stream(request: Request, max_bytes: int) -> AsyncGenerator[bytes, None]:
    """El cuerpo de la petición, cortado con 413 en cuanto pasa de ``max_bytes``."""
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise _too_large(max_bytes)
        yield chunk


def _validate_text(text: object) -> str | None:
    if text is None:
        return None
    if not isinstance(text, str):
        raise _invalid("texto: debe ser una cadena")
    if len(text) > MAX_TEXT:
        raise _invalid(f"texto: máximo {MAX_TEXT} caracteres")
    return text if text.strip() else None


def _validate_rewind(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    # history.db ids are SQLite INTEGERs: anything past 2**63 - 1 can never name a row.
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value < 2**63:
        raise _invalid("rebobinar_desde: debe ser un entero positivo")
    return value


def _validate_client_message_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _CLIENT_MESSAGE_ID.fullmatch(value):
        raise _invalid("client_message_id: de 1 a 64 letras, números, guiones o guiones bajos")
    return value


async def read_input(request: Request, max_upload_mb: int) -> Input:
    """Parsea el cuerpo del mensaje respetando el tope de subida.

    Raises:
        ErrorApi: 413 ``adjunto_demasiado_grande``; 422 ``solicitud_invalida`` si el cuerpo
            no es válido o no trae texto, ficheros ni voz.
    """
    max_bytes = max_upload_mb * 1024 * 1024
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise _too_large(max_bytes)

    kind = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if kind == "multipart/form-data":
        entry = await _read_multipart(request, max_bytes)
    elif kind == "application/json":
        entry = await _read_json(request, min(max_bytes, JSON_MAX))
    else:
        raise _invalid("El cuerpo debe ser application/json o multipart/form-data.")

    if entry.text is None and not entry.files and entry.voice is None:
        raise _invalid("El mensaje necesita texto, un fichero o una nota de voz.")
    if entry.voice is not None and entry.files:
        raise _invalid("Una nota de voz no se combina con ficheros en el mismo mensaje.")
    return entry


async def _read_json(request: Request, max_bytes: int) -> Input:
    body = bytearray()
    async for chunk in _bounded_stream(request, max_bytes):
        body += chunk
    try:
        data = json.loads(bytes(body))
    except ValueError:
        raise _invalid("El cuerpo no es un JSON válido.") from None
    if not isinstance(data, dict) or set(data) - {
        "texto",
        "rebobinar_desde",
        "client_message_id",
    }:
        raise _invalid(
            "El cuerpo JSON solo admite los campos texto, rebobinar_desde y client_message_id."
        )
    text = _validate_text(data.get("texto"))
    if text is None:
        raise _invalid("texto: el mensaje no puede estar vacío")
    return Input(
        text=text,
        rewind_from=_validate_rewind(data.get("rebobinar_desde")),
        client_message_id=_validate_client_message_id(data.get("client_message_id")),
    )


async def read_ephemeral_input(request: Request, max_upload_mb: int) -> Input:
    """Como ``read_input`` pero para el turno efímero: el JSON viaja en ``datos``.

    Multipart: una parte ``datos`` (JSON) más ``files[]`` / ``voz`` opcionales. JSON puro:
    el cuerpo ES ``datos``. Lo que traiga ``datos`` lo valida el turno efímero.
    """
    max_bytes = max_upload_mb * 1024 * 1024
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise _too_large(max_bytes)
    kind = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if kind == "multipart/form-data":
        entry = await _read_multipart(request, max_bytes, with_data=True)
    elif kind == "application/json":
        body = bytearray()
        async for chunk in _bounded_stream(request, min(max_bytes, DATA_MAX)):
            body += chunk
        entry = Input(data=bytes(body).decode("utf-8", errors="replace"))
    else:
        raise _invalid("El cuerpo debe ser application/json o multipart/form-data.")
    if entry.data is None:
        raise _invalid("Falta la parte datos.")
    if entry.voice is not None and entry.files:
        raise _invalid("Una nota de voz no se combina con ficheros en el mismo mensaje.")
    return entry


async def _read_multipart(request: Request, max_bytes: int, *, with_data: bool = False) -> Input:
    parser = MultiPartParser(
        request.headers,
        _bounded_stream(request, max_bytes),
        max_files=MAX_FILES + 1,
        max_fields=8,
        # el texto en UTF-8; el resto son ficheros (y, en el efímero, el historial)
        max_part_size=DATA_MAX if with_data else MAX_TEXT * 4 + 1024,
    )
    try:
        form = await parser.parse()
    except (MultiPartException, MultipartParseError):
        # ``MultipartParseError`` es de ``python-multipart`` y NO hereda del
        # ``MultiPartException`` de starlette: un cuerpo que no es multipart la lanza.
        raise _invalid("El cuerpo multipart no es válido.") from None

    entry = Input()
    try:
        if with_data:
            data = form.get("datos")
            entry.data = data if isinstance(data, str) else None
        else:
            entry.text = _validate_text(form.get("texto"))
            entry.rewind_from = _validate_rewind(form.get("rebobinar_desde"))
            entry.client_message_id = _validate_client_message_id(form.get("client_message_id"))
        for field, value in form.multi_items():
            if not isinstance(value, UploadFile):
                continue
            upload = Upload(value.filename, value.content_type, await value.read())
            if field == "voz":
                if entry.voice is not None:
                    raise _invalid("Solo se admite una nota de voz por mensaje.")
                entry.voice = upload
            elif field in _FILE_FIELDS:
                entry.files.append(upload)
            else:
                raise _invalid(f"Campo desconocido: {field[:40]}")
        if len(entry.files) > MAX_FILES:
            raise _invalid(f"Máximo {MAX_FILES} ficheros por mensaje.")
    finally:
        await form.close()
    return entry
