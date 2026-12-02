"""Canal Android: la API ``/v1`` (con SSE) que sirve a la app móvil.

Un canal = un paquete. Este es un canal GLOBAL (un listener por proceso, no por agente):
su config vive en ``listeners.android`` y el composition root lo construye una vez
con los agentes que declaran ``channels.android``. Ver ``wiring.py``.
"""
