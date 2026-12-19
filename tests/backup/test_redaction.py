"""Credentials are removed from YAML layers with the config module's single policy."""

from inaki.backup.redaction import redact_yaml
from inaki.backup.wiring import build_export_backup

_LAYER = """\
# operator comment
llm:
  provider: groq
  model: llama
providers:
  groq:
    api_key: gsk-REAL   # inline comment
    base_url: https://api.groq.com
admin:
  auth_key: admin-REAL
channels:
  telegram:
    token: 123:REAL
    allowed_chat_ids: [1, 2]
"""


def _policy():
    return build_export_backup()._is_secret


def test_secret_fields_are_deleted_not_placeholdered() -> None:
    clean, removed = redact_yaml(_LAYER, _policy())

    assert "REAL" not in clean
    assert set(removed) == {
        "providers.groq.api_key",
        "admin.auth_key",
        "channels.telegram.token",
    }
    # Everything else survives, comments and order included.
    assert "# operator comment" in clean
    assert "model: llama" in clean
    assert "base_url: https://api.groq.com" in clean
    assert "allowed_chat_ids: [1, 2]" in clean


def test_layer_without_secrets_comes_back_byte_identical() -> None:
    text = "llm:\n  model: x  # keep\n"
    assert redact_yaml(text, _policy()) == (text, [])


def test_non_mapping_layer_is_left_alone() -> None:
    assert redact_yaml("", _policy()) == ("", [])


def test_repeated_key_is_refused_without_quoting_any_value() -> None:
    import pytest

    from inaki.backup.redaction import parse_error_summary

    text = "providers:\n  groq:\n    api_key: gsk-OLD\n    api_key: gsk-NEW\n"
    with pytest.raises(Exception) as info:
        redact_yaml(text, _policy())
    summary = parse_error_summary(info.value)
    assert "repetida" in summary and "línea 4" in summary
    assert "gsk-" not in summary


def test_redact_yaml_with_values_returns_nested_plain_values() -> None:
    from inaki.backup.redaction import redact_yaml, redact_yaml_with_values

    text = "a:\n  token: 'abc'\n  port: 5\n  keys:\n    - x\n    - y\nb: 1\n"

    def secret(p: str) -> bool:
        return p in {"a.token", "a.port", "a.keys"}

    out, values = redact_yaml_with_values(text, secret)
    assert values == {"a.token": "abc", "a.port": 5, "a.keys": ["x", "y"]}
    assert type(values["a.token"]) is str and type(values["a.keys"]) is list
    assert "abc" not in out and "b: 1" in out
    assert redact_yaml(text, secret) == (out, ["a.token", "a.port", "a.keys"])
