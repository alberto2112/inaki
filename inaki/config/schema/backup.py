"""Bloque ``backup``: copias de seguridad que genera el daemon (harness-global).

Sección del schema de configuración. Solo declaraciones: sin I/O ni carga de YAML.
Importá desde ``inaki.config.schema`` (o ``inaki.config``).
"""

from __future__ import annotations

from pydantic import Field

from inaki.config.schema._base import UNSAFE_DEFAULT, _ConfigBaseModel


class BackupConfig(_ConfigBaseModel):
    """Copias de seguridad de la instancia (``inaki backup export``, la tool ``backup`` y
    ``POST /admin/backup/exports``).

    Recurso HARNESS-GLOBAL: las copias quedan en ``<home>/backups`` y se declara SOLO en
    ``global.yaml``. Ver ``docs/backup.md``.
    """

    retention_days: int = Field(default=7, ge=0, le=36500, json_schema_extra=UNSAFE_DEFAULT)
    """Días que se conserva cada copia de ``<home>/backups`` antes de caducar.

    Una copia caducada se borra en la siguiente exportación, sea del daemon o de
    ``inaki backup export`` (solo en ``<home>/backups``, no en un ``--output`` propio), y
    deja de poder descargarse. ``0`` desactiva la retención: las copias quedan hasta que
    las borres a mano. Entre 0 y 36500 (cien años)."""
