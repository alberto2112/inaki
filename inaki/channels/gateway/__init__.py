"""Canal gateway: la API ``/v1`` (con SSE) que sirve a la app móvil.

Un canal = un paquete. Este es un canal GLOBAL (un listener por proceso, no por agente):
su config vive en ``listeners.gateway`` y el composition root lo construye una vez
con los agentes que tienen ``channels.gateway.enabled: true``. Ver ``wiring.py``.
"""
