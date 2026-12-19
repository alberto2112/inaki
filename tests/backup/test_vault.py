import pytest

from inaki.backup import vault
from inaki.shared.errors import BackupError

PW = "correct horse battery"
ENTRIES = {"secret.key": b"k" * 40, "config/secrets.json": b'{"a": 1}', "data/x.db": b"\x00\x01"}


@pytest.fixture
def fast_kdf(monkeypatch):
    monkeypatch.setattr(vault, "KDF_PARAMS", {"n": 2**4, "r": 8, "p": 1})


def test_round_trip_real_parameters() -> None:
    data, block = vault.seal(ENTRIES, PW)
    assert block["n"] == 2**15 and block["r"] == 8 and block["p"] == 1
    assert vault.open_vault(data, PW) == ENTRIES


def test_wrong_password(fast_kdf) -> None:
    data, _ = vault.seal(ENTRIES, PW)
    with pytest.raises(BackupError) as ei:
        vault.open_vault(data, "wrong-password-1")
    assert str(ei.value) == "Contraseña incorrecta o copia de datos sensibles dañada."
    assert "wrong-password-1" not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_tampered_byte(fast_kdf) -> None:
    data, _ = vault.seal(ENTRIES, PW)
    bad = bytearray(data)
    bad[-5] ^= 1
    with pytest.raises(BackupError):
        vault.open_vault(bytes(bad), PW)


def test_bad_magic(fast_kdf) -> None:
    data, _ = vault.seal(ENTRIES, PW)
    with pytest.raises(BackupError):
        vault.open_vault(b"XXXX" + data[4:], PW)
    with pytest.raises(BackupError):
        vault.open_vault(b"", PW)


@pytest.mark.parametrize("name", ["/abs", "../x", "a/../b", "a\\b", "a\x00b", ""])
def test_unsafe_names_refused(fast_kdf, name) -> None:
    with pytest.raises(BackupError):
        vault.seal({name: b"x"}, PW)


def test_cap(fast_kdf, monkeypatch) -> None:
    monkeypatch.setattr(vault, "MAX_INNER_BYTES", 1024 * 1024)
    with pytest.raises(BackupError, match="supera 1 MiB"):
        vault.seal({"big": b"x" * (2 * 1024 * 1024)}, PW)


def test_manifest_block_has_no_values(fast_kdf) -> None:
    data, block = vault.seal({"secret.key": b"TOPSECRETVALUE"}, PW)
    text = repr(block)
    assert "TOPSECRETVALUE" not in text and PW not in text
    assert block["entries"] == ["secret.key"] and block["format"] == 1 and block["kdf"] == "scrypt"
    assert set(block) == {"format", "kdf", "n", "r", "p", "salt_b64", "entries"}
    assert b"TOPSECRETVALUE" not in data


def test_two_seals_differ(fast_kdf) -> None:
    a, ba = vault.seal(ENTRIES, PW)
    b, bb = vault.seal(ENTRIES, PW)
    assert a != b and ba["salt_b64"] != bb["salt_b64"]


def test_read_password_file(tmp_path) -> None:
    f = tmp_path / "pw"
    f.write_text("secret-pass\n\n")
    assert vault.read_password_file(f) == "secret-pass\n"
    f.write_text("secret-pass\n")
    assert vault.read_password_file(f) == "secret-pass"
    f.write_text("\n")
    with pytest.raises(BackupError):
        vault.read_password_file(f)
    with pytest.raises(BackupError):
        vault.read_password_file(tmp_path / "missing")


def test_validate_password() -> None:
    vault.validate_password("12345678")
    with pytest.raises(BackupError):
        vault.validate_password("1234567")
