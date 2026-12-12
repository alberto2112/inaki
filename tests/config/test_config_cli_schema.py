"""Guard de lo que el composition root deriva del schema para ``inaki config show``.

El use case no conoce el schema (regla hexagonal), así que ``inaki/config_cli.py``
le pasa dos cosas ya resueltas: los defaults y qué campos son credenciales. Si
esa extracción se desincroniza del schema, el dump miente — o peor, filtra.
"""

from __future__ import annotations

from inaki.config.introspection import schema_defaults, secret_paths


def test_defaults_bring_what_runtime_uses_without_yaml() -> None:
    defaults = schema_defaults()

    # Bloques con default en el schema: sin ellos el dump mostraría solo lo escrito.
    assert defaults["llm"]["temperature"] == 0.7
    assert defaults["llm"]["timeout_seconds"] == 60
    assert defaults["tools"]["semantic_routing_top_k"] > 0


def test_defaults_do_not_invent_optional_blocks() -> None:
    """``transcription``/``photos`` son ``None`` por default: no son "config efectiva"."""
    defaults = schema_defaults()

    assert "transcription" not in defaults
    assert "photos" not in defaults


def test_credentials_declared_in_schema_are_detected() -> None:
    paths = secret_paths()

    assert "admin.auth_key" in paths
    assert "channels.telegram.token" in paths
    assert "channels.telegram.broadcast.auth" in paths, "el secreto anidado también cuenta"


def test_operator_keyed_dicts_use_wildcard() -> None:
    """La clave de ``providers`` la elige el operador: el schema no la conoce."""
    paths = secret_paths()

    assert "providers.*.api_key" in paths


def test_no_invented_paths_that_no_yaml_can_have() -> None:
    """Descender por un dict indexado daría ``providers.api_key`` — un path falso.

    Si aparece, el dump listaría una credencial pendiente que no existe y el
    operador iría a buscar dónde configurarla.
    """
    paths = secret_paths()

    assert "providers.api_key" not in paths
    assert "channels.api_key" not in paths


def test_every_schema_credential_is_covered() -> None:
    """Barrido: ningún campo marcado ``secret`` puede quedar fuera de la lista.

    Un secreto no cubierto se imprimiría EN CLARO en ``config show``.
    """
    import inspect

    from pydantic import BaseModel

    import inaki.config.schema as schema

    paths = secret_paths()
    covered_leaves = {p.split(".")[-1] for p in paths}

    missing: list[str] = []
    for _, kind in inspect.getmembers(schema, inspect.isclass):
        if not issubclass(kind, BaseModel) or kind.__module__ != schema.__name__:
            continue
        for name, field in kind.model_fields.items():
            extra = field.json_schema_extra or {}
            if isinstance(extra, dict) and extra.get("secret"):
                if name not in covered_leaves:
                    missing.append(f"{kind.__name__}.{name}")

    assert not missing, f"credenciales que `config show` imprimiría en claro: {missing}"
