"""Capacidades que el modelo de config de un canal DECLARA, por estructura.

El composition root decide cosas que dependen de qué canales tiene un agente (si
construye la transcripción de voz, a qué canales les antepone la hora el prompt)
sin conocer ningún canal: recorre ``AgentConfig.channels`` y pregunta qué
capacidades declara cada bloque. Un canal las adopta teniendo el campo; no
importa nada de acá.

Viven en ``inaki.shared`` porque las consumen el composition root y los modelos
de los canales, y ``shared`` es lo único que ambos pueden importar sin cruzar la
ley de capas.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class ConVoz(Protocol):
    """El canal acepta notas de voz (hay que construir el transcriptor)."""

    voice_enabled: bool


@runtime_checkable
class ConTimestamp(Protocol):
    """El canal pide anteponer la hora a cada mensaje del usuario en el prompt."""

    add_llm_timestamp: bool
