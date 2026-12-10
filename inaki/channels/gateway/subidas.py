"""Leer el cuerpo de ``POST /v1/sessions/{id}/messages``: JSON ``{texto}`` o ``multipart/form-data``.

El tope ``max_upload_mb`` se hace cumplir DOS veces: con ``Content-Length`` ANTES de leer
nada, y mientras se lee (un cliente puede mentir o mandar ``chunked``). Pasado el tope se
corta la lectura: ni la memoria ni el disco dependen de lo que el cliente declare.

Campos del multipart: ``texto`` (opcional), ``files`` / ``files[]`` (0..N) y ``voz`` (0..1).
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from fastapi import Request
from starlette.datastructures import UploadFile
from python_multipart.exceptions import MultipartParseError
from starlette.formparsers import MultiPartException, MultiPartParser

from inaki.channels.gateway.errores import ErrorApi

TEXTO_MAXIMO = 20_000
"""Caracteres máximos de un mensaje: un tope sano, muy por encima de lo que se teclea."""
MAX_FICHEROS = 10
"""Ficheros por mensaje (sin contar la voz)."""
JSON_MAXIMO = 256 * 1024
"""Bytes máximos de un cuerpo JSON: es solo texto."""
_CAMPOS_FICHERO = ("files", "files[]")
DATOS_MAXIMO = 4 * 1024 * 1024
"""Bytes máximos de la parte ``datos`` (el historial del turno efímero). El tope con motivo
explícito (422) lo pone el turno efímero; este solo evita que el parser lea sin límite."""


@dataclass(frozen=True)
class Subida:
    """Un fichero subido, ya en memoria (acotado por ``max_upload_mb``)."""

    nombre: str | None
    mime: str | None
    datos: bytes


@dataclass
class Entrada:
    """Lo que trae un mensaje de la app."""

    texto: str | None = None
    ficheros: list[Subida] = field(default_factory=list)
    voz: Subida | None = None
    datos: str | None = None
    """El JSON de la parte ``datos`` (solo en el turno efímero; el resto lo ignora)."""


def _demasiado_grande(max_bytes: int) -> ErrorApi:
    return ErrorApi(
        413,
        "adjunto_demasiado_grande",
        f"El mensaje supera el máximo permitido ({max_bytes / (1024 * 1024):g} MB).",
    )


def _invalida(detalle: str) -> ErrorApi:
    return ErrorApi(422, "solicitud_invalida", detalle)


async def _flujo_acotado(request: Request, max_bytes: int) -> AsyncGenerator[bytes, None]:
    """El cuerpo de la petición, cortado con 413 en cuanto pasa de ``max_bytes``."""
    total = 0
    async for trozo in request.stream():
        total += len(trozo)
        if total > max_bytes:
            raise _demasiado_grande(max_bytes)
        yield trozo


def _validar_texto(texto: object) -> str | None:
    if texto is None:
        return None
    if not isinstance(texto, str):
        raise _invalida("texto: debe ser una cadena")
    if len(texto) > TEXTO_MAXIMO:
        raise _invalida(f"texto: máximo {TEXTO_MAXIMO} caracteres")
    return texto if texto.strip() else None


async def leer_entrada(request: Request, max_upload_mb: int) -> Entrada:
    """Parsea el cuerpo del mensaje respetando el tope de subida.

    Raises:
        ErrorApi: 413 ``adjunto_demasiado_grande``; 422 ``solicitud_invalida`` si el cuerpo
            no es válido o no trae texto, ficheros ni voz.
    """
    max_bytes = max_upload_mb * 1024 * 1024
    declarado = request.headers.get("content-length")
    if declarado is not None and declarado.isdigit() and int(declarado) > max_bytes:
        raise _demasiado_grande(max_bytes)

    tipo = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if tipo == "multipart/form-data":
        entrada = await _leer_multipart(request, max_bytes)
    elif tipo == "application/json":
        entrada = await _leer_json(request, min(max_bytes, JSON_MAXIMO))
    else:
        raise _invalida("El cuerpo debe ser application/json o multipart/form-data.")

    if entrada.texto is None and not entrada.ficheros and entrada.voz is None:
        raise _invalida("El mensaje necesita texto, un fichero o una nota de voz.")
    if entrada.voz is not None and entrada.ficheros:
        raise _invalida("Una nota de voz no se combina con ficheros en el mismo mensaje.")
    return entrada


async def _leer_json(request: Request, max_bytes: int) -> Entrada:
    cuerpo = bytearray()
    async for trozo in _flujo_acotado(request, max_bytes):
        cuerpo += trozo
    try:
        datos = json.loads(bytes(cuerpo))
    except ValueError:
        raise _invalida("El cuerpo no es un JSON válido.") from None
    if not isinstance(datos, dict) or set(datos) - {"texto"}:
        raise _invalida("El cuerpo JSON solo admite el campo texto.")
    texto = _validar_texto(datos.get("texto"))
    if texto is None:
        raise _invalida("texto: el mensaje no puede estar vacío")
    return Entrada(texto=texto)


async def leer_entrada_efimera(request: Request, max_upload_mb: int) -> Entrada:
    """Como ``leer_entrada`` pero para el turno efímero: el JSON viaja en ``datos``.

    Multipart: una parte ``datos`` (JSON) más ``files[]`` / ``voz`` opcionales. JSON puro:
    el cuerpo ES ``datos``. Lo que traiga ``datos`` lo valida el turno efímero.
    """
    max_bytes = max_upload_mb * 1024 * 1024
    declarado = request.headers.get("content-length")
    if declarado is not None and declarado.isdigit() and int(declarado) > max_bytes:
        raise _demasiado_grande(max_bytes)
    tipo = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if tipo == "multipart/form-data":
        entrada = await _leer_multipart(request, max_bytes, con_datos=True)
    elif tipo == "application/json":
        cuerpo = bytearray()
        async for trozo in _flujo_acotado(request, min(max_bytes, DATOS_MAXIMO)):
            cuerpo += trozo
        entrada = Entrada(datos=bytes(cuerpo).decode("utf-8", errors="replace"))
    else:
        raise _invalida("El cuerpo debe ser application/json o multipart/form-data.")
    if entrada.datos is None:
        raise _invalida("Falta la parte datos.")
    if entrada.voz is not None and entrada.ficheros:
        raise _invalida("Una nota de voz no se combina con ficheros en el mismo mensaje.")
    return entrada


async def _leer_multipart(request: Request, max_bytes: int, *, con_datos: bool = False) -> Entrada:
    parser = MultiPartParser(
        request.headers,
        _flujo_acotado(request, max_bytes),
        max_files=MAX_FICHEROS + 1,
        max_fields=8,
        # el texto en UTF-8; el resto son ficheros (y, en el efímero, el historial)
        max_part_size=DATOS_MAXIMO if con_datos else TEXTO_MAXIMO * 4 + 1024,
    )
    try:
        formulario = await parser.parse()
    except (MultiPartException, MultipartParseError):
        # ``MultipartParseError`` es de ``python-multipart`` y NO hereda del
        # ``MultiPartException`` de starlette: un cuerpo que no es multipart la lanza.
        raise _invalida("El cuerpo multipart no es válido.") from None

    entrada = Entrada()
    try:
        if con_datos:
            datos = formulario.get("datos")
            entrada.datos = datos if isinstance(datos, str) else None
        else:
            entrada.texto = _validar_texto(formulario.get("texto"))
        for campo, valor in formulario.multi_items():
            if not isinstance(valor, UploadFile):
                continue
            subida = Subida(valor.filename, valor.content_type, await valor.read())
            if campo == "voz":
                if entrada.voz is not None:
                    raise _invalida("Solo se admite una nota de voz por mensaje.")
                entrada.voz = subida
            elif campo in _CAMPOS_FICHERO:
                entrada.ficheros.append(subida)
            else:
                raise _invalida(f"Campo desconocido: {campo[:40]}")
        if len(entrada.ficheros) > MAX_FICHEROS:
            raise _invalida(f"Máximo {MAX_FICHEROS} ficheros por mensaje.")
    finally:
        await formulario.close()
    return entrada
