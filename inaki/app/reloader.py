"""
DaemonReloader — coordina reinicios in-place del proceso del daemon.

NO es un puerto del dominio: reload no es un concepto de negocio, es un concern
del proceso. Vive en infraestructura y lo consumen los inbound adapters
(admin REST, Telegram bot) para señalar al runner que debe cerrar todos los
channels, recargar config y volver a levantar todo.

El runner expone `wait_for_reload()` en su `asyncio.wait(..., FIRST_COMPLETED)`
junto con las tasks de channels y la señal de shutdown — cuando alguien llama
`request_reload()`, el runner cancela las tasks, ejecuta `app_container.shutdown()`,
re-bootstrappea config y vuelve a levantar el ciclo.
"""

from __future__ import annotations

import asyncio

from inaki.config.ports import ReloadMode
from inaki.config.runtime_overrides import RuntimeOverrides


class DaemonReloader:
    """Señal de reload con dos modos (feature ``config-set-efimero``).

    - ``request_reload()`` — MANUAL (las tres puertas: ``POST /admin/reload``,
      ``inaki reload`` y ``/reload`` de Telegram): descarta los overrides de runtime
      EN EL MOMENTO del pedido y devuelve una línea por cada uno descartado. Descartar
      acá hace imposible que un ``config set`` posterior sobreviva: el use case ve
      ``modo == "descartar"`` y rechaza.
    - ``request_reload_to_apply()`` — solo ``config set``: el store se conserva y
      el bootstrap lo lee. Si ya hay un manual pendiente no lo pisa (gana el manual).

    ``overrides`` es opcional para que quien construye el reloader pelado (tests) no
    tenga que armar un store.
    """

    def __init__(self, overrides: RuntimeOverrides | None = None) -> None:
        self._event = asyncio.Event()
        self._overrides = overrides
        self._mode: ReloadMode | None = None

    @property
    def mode(self) -> ReloadMode | None:
        return self._mode

    def request_reload(self) -> list[str]:
        discarded = self._overrides.discard_all() if self._overrides is not None else []
        self._mode = "descartar"
        self._event.set()
        return discarded

    def request_reload_to_apply(self) -> None:
        if self._mode is None:
            self._mode = "aplicar"
        self._event.set()

    async def wait_for_reload(self) -> None:
        await self._event.wait()

    def was_triggered(self) -> bool:
        return self._event.is_set()
