"""Settings VO del módulo de identidad.

El composition root lo arma desde ``IdentityConfig``; el módulo declara lo que necesita
sin importar ``inaki.config``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class IdentitySettings:
    """Path ya resuelto de ``identity.db``, vida de los tokens y límite de canjes."""

    db_filename: str
    token_ttl_invitation_hours: int = 24
    token_ttl_self_service_minutes: int = 15
    failed_redemptions_per_hour: int = 5
