"""Módulo de identidad de usuario (harness-global).

Quién es cada persona, por qué puertas (canales) entra y los tokens de registro que
vinculan una puerta nueva. Solo conoce el kernel y ``inaki.shared``; el único fichero
con permiso para importar ``inaki.config`` es su ``wiring.py``.
"""
