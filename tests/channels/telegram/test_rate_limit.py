"""``GroupRateLimit``: intervenciones consecutivas + cooldown, aislado del bot y de ``/ratelimit``.

El contrato que prueban estos tests: un agente puede responder ``max_count``
veces SEGUIDAS en un chat; la última dispara un cooldown de ``window_seconds``
contado desde esa intervención; un humano lo re-arma al instante.
"""

from __future__ import annotations

from inaki.channels.telegram.rate_limit import GroupRateLimit


class _Clock:
    """Fuente de tiempo inyectable: los cooldowns se prueban sin dormir."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _policy(
    *, enabled: bool = True, max_count: int = 2, window: int = 60
) -> tuple[GroupRateLimit, _Clock]:
    clock = _Clock()
    return (
        GroupRateLimit(
            enabled=enabled,
            agent_id="dev",
            max_count=max_count,
            window_seconds=window,
            _now=clock,
        ),
        clock,
    )


def test_disabled_everything_is_noop() -> None:
    p, _ = _policy(enabled=False, max_count=1)
    assert not p.enabled
    for _ in range(5):
        p.record_response("-1")
        assert p.cooldown("-1") is None, "sin behavior=autonomous no se limita nada"


def test_replies_up_to_max_count_in_a_row_and_enters_cooldown() -> None:
    p, _ = _policy(max_count=2)
    assert p.cooldown("-1") is None
    p.record_response("-1")
    assert p.cooldown("-1") is None, "la primera no agota el presupuesto"
    p.record_response("-1")
    cooling_down = p.cooldown("-1")
    assert cooling_down is not None
    assert cooling_down.consecutive == 2
    assert cooling_down.retry_in == 60.0
    assert p.cooldown("-2") is None, "el presupuesto es por chat"


def test_cooldown_counts_from_last_intervention() -> None:
    """La diferencia con la ventana fija: el reloj lo arranca el agente al hablar."""
    p, clock = _policy(max_count=2, window=200)
    p.record_response("-1")
    clock.advance(180.0)  # el otro bot marcó el ritmo durante 3 minutos
    p.record_response("-1")

    cooling_down = p.cooldown("-1")
    assert cooling_down is not None and cooling_down.retry_in == 200.0, (
        "el cooldown dura la ventana entera desde la 2da respuesta, "
        "no lo que quedaba de una ventana abierta en el primer mensaje"
    )
    clock.advance(199.9)
    assert p.cooldown("-1") is not None
    clock.advance(0.2)
    assert p.cooldown("-1") is None, "vencido, se re-arma solo"


def test_human_rearms_instantly() -> None:
    p, _ = _policy(max_count=1)
    p.record_response("-1")
    assert p.cooldown("-1") is not None
    p.reset("-1")
    assert p.cooldown("-1") is None
    p.record_response("-1")
    assert p.cooldown("-1") is not None, "el contador arrancó de cero, no de uno"


def test_human_in_one_chat_does_not_rearm_another() -> None:
    p, _ = _policy(max_count=1)
    p.record_response("-1")
    p.record_response("-2")
    p.reset("-1")
    assert p.cooldown("-1") is None
    assert p.cooldown("-2") is not None


def test_only_what_was_emitted_counts() -> None:
    """``cooldown()`` es un gate sin efectos: preguntar no gasta presupuesto."""
    p, _ = _policy(max_count=2)
    for _ in range(10):
        assert p.cooldown("-1") is None
    p.record_response("-1")
    assert p.cooldown("-1") is None


def test_bot_to_bot_loop_ends_without_human() -> None:
    """Regresión del incidente: dos autónomos turnándose no se cortaban nunca.

    Con la ventana fija, el ciclo bot-a-bot (~70s) giraba la ventana antes de
    agotarla y el contador volvía a 1 solo. Con intervenciones consecutivas, el
    agente se calla y NO vuelve hasta que pase el cooldown entero.
    """
    p, clock = _policy(max_count=2, window=300)
    answers = 0
    for _ in range(40):  # 40 turnos del otro bot, ~47 minutos de reloj
        if p.cooldown("-1") is None:
            p.record_response("-1")
            answers += 1
        clock.advance(70.0)
    assert answers == 14, (
        "de 40 turnos del otro bot solo 14 se contestan: 2 seguidas y a enfriar. "
        "Sin humano el caudal queda acotado por la config, no por el ritmo que "
        "impone el otro bot (con la ventana fija se contestaban los 40)"
    )


def test_set_and_restore_defaults_mutate_count_and_cooldown() -> None:
    p, _ = _policy(max_count=5, window=60)

    p.set(7, 300)
    assert p.max_count == 7 and p.window_seconds == 300
    p.set(3)
    assert p.max_count == 3 and p.window_seconds == 300, "sin window no la toca"

    p.restore_defaults()
    assert p.max_count == 5 and p.default_max_count == 5
    assert p.window_seconds == 60 and p.default_window_seconds == 60
