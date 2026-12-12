"""Test de drift: la doc derivada del schema no puede quedar obsoleta.

Regenera cada artefacto desde el schema Pydantic y lo compara con el fichero
committeado. Si falla, el schema cambió y nadie regeneró la doc: correr
`inaki gen-docs`.

Cubre los dos artefactos generados:
  - `docs/config-reference.md`   — el drift `memory.*` que motivó el test.
  - `config/global.example.yaml` — se mantenía a mano y llegó a tener CINCO
    bloques del schema sin documentar (`scheduler`, `transcription`,
    `delegation`, `photos`, `knowledge`).
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from pydantic import BaseModel

from inaki.config.channels import registered_channels
from inaki.config.docs import generate_config_reference, generate_global_example
from inaki.config.schema import AgentConfig, GlobalConfig

_ROOT = Path(__file__).resolve().parents[2]
_REFERENCE = _ROOT / "docs" / "config-reference.md"
_EXAMPLE = _ROOT / "config" / "global.example.yaml"


def _flatten(text: str) -> str:
    """Colapsa todo el whitespace: compara CONTENIDO, no envoltura de línea."""
    return re.sub(r"\s+", " ", text).strip()


def _schema_models() -> list[type[BaseModel]]:
    """Todos los modelos alcanzables desde las raíces, incluidos los canales."""
    seen: list[type[BaseModel]] = []

    def walk(model: type[BaseModel]) -> None:
        if model in seen:
            return
        seen.append(model)
        for field in model.model_fields.values():
            annotation = field.annotation
            candidates = getattr(annotation, "__args__", ()) or (annotation,)
            for sub in candidates:
                if inspect.isclass(sub) and issubclass(sub, BaseModel):
                    walk(sub)

    roots: list[type[BaseModel]] = [
        GlobalConfig,
        AgentConfig,
        *(c.model for c in registered_channels().values()),
        *(c.global_model for c in registered_channels().values() if c.global_model),
    ]
    for root in roots:
        walk(root)
    return seen


def test_config_reference_no_drift() -> None:
    generated = generate_config_reference()
    actual = _REFERENCE.read_text(encoding="utf-8")
    assert generated == actual, (
        "docs/config-reference.md está desincronizado del schema de config. "
        "Regeneralo con `inaki gen-docs`."
    )


def test_global_example_no_drift() -> None:
    generated = generate_global_example()
    actual = _EXAMPLE.read_text(encoding="utf-8")
    assert generated == actual, (
        "config/global.example.yaml está desincronizado del schema de config. "
        "Regeneralo con `inaki gen-docs`."
    )


def test_config_reference_publishes_WHOLE_docstrings() -> None:
    """Nada de lo escrito en el schema puede quedarse sin publicar.

    El test de drift de arriba NO cubre esto: compara byte a byte contra el
    fichero, así que un renderer que vuelva a recortar al primer párrafo pasa
    limpio en cuanto alguien corre `inaki gen-docs`. El agujero es silencioso y
    ya ocurrió — la referencia publicaba 12.800 de 44.500 caracteres, y lo que
    faltaba era la lista de adapters de `llm.provider`: el operador que quería
    declarar un provider a mano no tenía dónde leer qué valores existen.

    El invariante "documentá el parámetro en su docstring del schema" solo se
    sostiene si ese docstring LLEGA. Si no llega, empuja a escribir la doc en
    otro lado — que es exactamente lo que el invariante prohíbe.
    """
    generated = _flatten(generate_config_reference())
    missing: list[str] = []

    for model in _schema_models():
        sources = [("(docstring de clase)", inspect.getdoc(model))]
        sources += [(name, f.description) for name, f in model.model_fields.items()]
        for name, text in sources:
            if not text:
                continue
            for paragraph in re.split(r"\n\s*\n", inspect.cleandoc(text)):
                flattened = _flatten(paragraph)
                if flattened and flattened not in generated:
                    missing.append(f"{model.__name__}.{name}: {flattened[:90]}…")

    assert not missing, (
        "docs/config-reference.md no publica todo lo escrito en el schema — "
        "el renderer está recortando:\n  " + "\n  ".join(missing)
    )


def test_global_example_is_valid_yaml() -> None:
    """El ejemplo tiene que parsear: es lo primero que copia un operador."""
    import yaml

    from inaki.config import GlobalConfig

    data = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))

    assert isinstance(data, dict)
    missing = set(GlobalConfig.model_fields) - set(data)
    assert not missing, f"bloques del schema ausentes del ejemplo: {sorted(missing)}"


def test_global_example_is_accepted_by_schema_itself() -> None:
    """Que parsee como YAML no alcanza: el schema tiene que ACEPTARLO.

    Desde que la config falla ruidoso (`config-falla-ruidoso`), un ejemplo que
    el runtime rechazaría es peor que no tenerlo: el operador copia el bloque y
    el daemon no arranca. Este guard cazó `knowledge.sources` emitido como
    bloque anidado cuando el schema espera una lista.
    """
    import inspect
    from typing import get_args

    import yaml

    from inaki.config import GlobalConfig

    data = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    rejected: list[str] = []

    for name, value in data.items():
        field = GlobalConfig.model_fields.get(name)
        if field is None or not isinstance(value, dict):
            continue
        model = next(
            (
                a
                for a in (field.annotation, *get_args(field.annotation))
                if inspect.isclass(a) and hasattr(a, "model_fields")
            ),
            None,
        )
        if model is None:
            continue
        try:
            model(**value)
        except Exception as exc:  # noqa: BLE001 — cualquier rechazo cuenta
            rejected.append(f"{name}: {str(exc).splitlines()[1].strip()}")

    assert not rejected, "el ejemplo documenta config que el schema rechaza:\n" + "\n".join(
        rejected
    )
