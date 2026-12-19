"""Removes credentials from a YAML config layer before it is packed.

A secret field is DELETED, never replaced with a placeholder: a placeholder would load
as a wrong value (``config-falla-ruidoso``), while a missing key is either filled by the
destination's own value on import or reported as missing. The comments and order of the
operator's file are kept (round-trip ``ruamel``).

Which paths are secret is not decided here: the predicate comes from ``inaki.config``
(``is_secret_path`` over the schema's ``secret`` marks), the single redaction policy.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import Any

from ruamel.yaml import YAML


def _plain(value: Any) -> object:
    """Converts ruamel round-trip nodes/scalars to plain Python values."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    return str(value)


def _prune(
    node: Any,
    prefix: tuple[str, ...],
    is_secret: Callable[[str], bool],
    values: dict[str, object],
) -> list[str]:
    removed: list[str] = []
    if not isinstance(node, dict):
        return removed
    for key in list(node.keys()):
        path = prefix + (str(key),)
        dotted = ".".join(path)
        value = node[key]
        if not isinstance(value, dict) and is_secret(dotted):
            values[dotted] = _plain(value)
            del node[key]
            removed.append(dotted)
            continue
        removed.extend(_prune(value, path, is_secret, values))
    return removed


def parse_error_summary(exc: Exception) -> str:
    """Where and what kind of YAML error, WITHOUT the parser's own message.

    ruamel quotes the offending text (a duplicate key comes with both values), and that
    text may be a credential: it must not reach a terminal or a log.
    """
    mark = getattr(exc, "problem_mark", None)
    where = f" en la línea {mark.line + 1}, columna {mark.column + 1}" if mark else ""
    if type(exc).__name__ == "DuplicateKeyError":
        return f"hay una clave repetida{where} (el arranque usa la última; borrá la otra)"
    return f"{type(exc).__name__}{where}"


def redact_yaml_with_values(
    text: str, is_secret: Callable[[str], bool]
) -> tuple[str, dict[str, object]]:
    """Like :func:`redact_yaml`, also returning ``{dotted_path: original_value}``.

    The values are plain Python (str, int, float, bool, list, dict). They are meant for
    the encrypted vault only: never log or print them.
    """
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    data = yaml.load(text)
    if not isinstance(data, dict):
        return text, {}
    values: dict[str, object] = {}
    removed = _prune(data, (), is_secret, values)
    if not removed:
        return text, {}
    out = io.StringIO()
    yaml.dump(data, out)
    return out.getvalue(), values


def redact_yaml(text: str, is_secret: Callable[[str], bool]) -> tuple[str, list[str]]:
    """Returns ``(yaml_without_secrets, removed_dotted_paths)``.

    A file that is not a mapping (empty, a bare scalar) comes back unchanged. A repeated
    key is refused (ruamel would keep the FIRST value while the startup loader keeps the
    last one, so the copy would not be the config the instance runs).
    """
    redacted, values = redact_yaml_with_values(text, is_secret)
    return redacted, list(values)
