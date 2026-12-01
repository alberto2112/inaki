"""Bloque ``identity``: identidad de usuario (harness-global).

Sección del schema de configuración. Solo declaraciones: sin I/O ni carga de YAML.
Importá desde ``inaki.config.schema`` (o ``inaki.config``).
"""

from __future__ import annotations

from pydantic import ConfigDict, Field

from inaki.config.schema._base import RuntimePath, _ConfigBaseModel


class IdentityConfig(_ConfigBaseModel):
    """Identidad de usuario: quién es cada persona y por qué puertas (canales) entra.

    Recurso HARNESS-GLOBAL: se declara SOLO en ``global.yaml`` y todos los agentes
    comparten una única ``identity.db``. Un usuario se da de alta con
    ``inaki users add`` y vincula cada puerta (por ejemplo su chat de Telegram)
    canjeando un token de registro de un solo uso.
    """

    model_config = ConfigDict(validate_default=True)  # RuntimePath en los defaults

    db_filename: RuntimePath = "data/identity.db"
    """Fichero SQLite con usuarios, tokens de registro y vínculos.

    Relativo al home de instancia; se reancla con ``--home`` / ``INAKI_HOME``. Un
    path absoluto se usa tal cual. Es el mismo fichero que usa ``inaki users``
    desde la CLI, así que una revocación hecha ahí rige en el mensaje siguiente."""

    token_ttl_invitacion_hours: int = Field(default=24, gt=0)
    """Vida, en horas, de un token emitido por un operador (``inaki users add`` o
    ``token``) para invitar a alguien o sumar una puerta. Es larga porque el token
    se le pasa a otra persona. Debe ser mayor que 0."""

    token_ttl_autoservicio_minutes: int = Field(default=15, gt=0)
    """Vida, en minutos, de un token que un usuario pide para sí mismo desde una
    conversación privada. Es corta porque se usa enseguida. Emitir uno nuevo
    invalida el pendiente anterior. Debe ser mayor que 0."""

    canjes_fallidos_por_hora: int = Field(default=5, gt=0)
    """Canjes fallidos tolerados por ``(canal, id_externo)`` y por hora.

    Superado el límite, el intento siguiente no se valida y no recibe respuesta
    durante el resto de la hora. El contador vive en memoria del proceso: un
    reinicio lo resetea. Debe ser mayor que 0."""
