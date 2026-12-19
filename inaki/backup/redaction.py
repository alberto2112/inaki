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


def _prune(node: Any, prefix: tuple[str, ...], is_secret: Callable[[str], bool]) -> list[str]:
    removed: list[str] = []
    if not isinstance(node, dict):
        return removed
    for key in list(node.keys()):
        path = prefix + (str(key),)
        dotted = ".".join(path)
        value = node[key]
        if not isinstance(value, dict) and is_secret(dotted):
            del node[key]
            removed.append(dotted)
            continue
        removed.extend(_prune(value, path, is_secret))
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


def redact_yaml(text: str, is_secret: Callable[[str], bool]) -> tuple[str, list[str]]:
    """Returns ``(yaml_without_secrets, removed_dotted_paths)``.

    A file that is not a mapping (empty, a bare scalar) comes back unchanged. A repeated
    key is refused (ruamel would keep the FIRST value while the startup loader keeps the
    last one, so the copy would not be the config the instance runs).
    """
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    data = yaml.load(text)
    if not isinstance(data, dict):
        return text, []
    removed = _prune(data, (), is_secret)
    if not removed:
        return text, []
    out = io.StringIO()
    yaml.dump(data, out)
    return out.getvalue(), removed
