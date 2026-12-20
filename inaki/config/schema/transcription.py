"""Bloque ``transcription``: transcripción de voz.

Sección del schema de configuración. Solo declaraciones: sin I/O ni carga de YAML.
Importá desde ``inaki.config.schema`` (o ``inaki.config``).
"""

from __future__ import annotations

from inaki.config.schema._base import _ConfigBaseModel


class TranscriptionConfig(_ConfigBaseModel):
    """Config de la transcripción de audio (opcional).

    Sin el bloque (ni en el agente ni en el global), o sin ``enabled: true``, el
    agente no transcribe: los audios que llegan por un canal quedan en el historial
    como marcador ``@audio``, sin disparar turno (Telegram), o la nota de voz se
    guarda igual, sin transcribir, y la app recibe un aviso (gateway)."""

    enabled: bool = False
    """Si el agente transcribe los audios que le llegan por cualquier canal (notas de
    voz, audios, video notes). Apagado por defecto, como cualquier capacidad que manda
    datos a un servicio externo: hay que pedirlo con ``enabled: true``. Se pisa por
    agente: el global puede declarar el provider y cada agente encenderlo o apagarlo.
    No tiene que ver con que el agente hable.

    Antes se decidía por canal con ``channels.<canal>.voice_enabled``."""

    provider: str = "groq"
    """KEY del registry ``providers:`` que transcribe (endpoint Whisper OpenAI-compat)."""

    model: str = "whisper-large-v3-turbo"
    """Modelo de transcripción, en el nombre que espera el provider."""

    language: str | None = None
    """Idioma esperado del audio en ISO-639-1 (``"es"``, ``"en"``). ``null`` → autodetect.

    Es solo el default: el canal puede pasar un idioma por llamada y ese gana.
    Fijarlo mejora la precisión cuando se sabe que el audio siempre viene en un
    idioma; una cadena vacía no se manda al provider."""

    timeout_seconds: int = 60
    """Timeout HTTP del request de transcripción, en segundos."""

    max_audio_mb: int = 25
    """Tamaño máximo del audio en MB. Un fichero mayor se rechaza ANTES de subirlo.

    El límite se chequea localmente y levanta ``TranscriptionFileTooLargeError``
    sin gastar red ni cuota. El default ``25`` es el techo del endpoint de Groq
    Whisper — subirlo por encima de lo que acepta el provider solo cambia dónde
    falla."""
