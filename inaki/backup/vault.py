"""Password-protected vault for the sensitive tier of a backup (``secrets.enc``).

Layout: ``MAGIC + salt(16) + Fernet token``. The Fernet key is scrypt(password, salt)
and the payload is an in-memory ZIP of the sensitive entries. Passwords never reach an
exception message, a log or a repr.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import zipfile
from pathlib import Path, PurePosixPath

from cryptography.fernet import Fernet, InvalidToken

from inaki.shared.errors import BackupError

MAGIC = b"INAKIVAULT1\n"
SALT_BYTES = 16
KDF_PARAMS: dict[str, int] = {"n": 2**15, "r": 8, "p": 1}
MAX_INNER_BYTES = 64 * 1024 * 1024
MIN_PASSWORD_LENGTH = 8
_WRONG_PASSWORD = "Contraseña incorrecta o copia de datos sensibles dañada."
_FIXED_DATE = (1980, 1, 1, 0, 0, 0)


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise BackupError(f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.")


def read_password_file(path: Path) -> str:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise BackupError("No se pudo leer el fichero de contraseña.") from None
    if raw.endswith("\r\n"):
        raw = raw[:-2]
    elif raw.endswith("\n"):
        raw = raw[:-1]
    if not raw:
        raise BackupError("El fichero de contraseña está vacío.")
    return raw


def _check_name(name: str) -> None:
    bad = (
        not name
        or name.startswith("/")
        or "\\" in name
        or "\x00" in name
        or ".." in PurePosixPath(name).parts
        or name.endswith("/")
    )
    if bad:
        raise BackupError(f"Nombre de entrada no válido en la copia de datos sensibles: {name!r}")


def _derive_key(password: str, salt: bytes, params: dict[str, int]) -> bytes:
    n, r, p = params["n"], params["r"], params["p"]
    raw = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=128 * r * (n + p + 2) + 1024 * 1024,
        dklen=32,
    )
    return base64.urlsafe_b64encode(raw)


def seal(entries: dict[str, bytes], password: str) -> tuple[bytes, dict[str, object]]:
    """Encrypts ``entries``; returns the sealed bytes and the manifest ``vault`` block."""
    names = sorted(entries)
    for name in names:
        _check_name(name)
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in names:
            total += len(entries[name])
            if total > MAX_INNER_BYTES:
                cap = MAX_INNER_BYTES // (1024 * 1024)
                raise BackupError(
                    f"La copia de datos sensibles supera {cap} MiB: "
                    "excluí extensiones o bases de datos con estado grande."
                )
            info = zipfile.ZipInfo(name, date_time=_FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, entries[name])
    salt = os.urandom(SALT_BYTES)
    params = dict(KDF_PARAMS)
    token = Fernet(_derive_key(password, salt, params)).encrypt(buf.getvalue())
    block: dict[str, object] = {
        "format": 1,
        "kdf": "scrypt",
        "n": params["n"],
        "r": params["r"],
        "p": params["p"],
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "entries": names,
    }
    return MAGIC + salt + token, block


def open_vault(
    data: bytes, password: str, params: dict[str, int] | None = None
) -> dict[str, bytes]:
    """Decrypts a sealed vault. Wrong password or tampering → ``BackupError``."""
    if not data.startswith(MAGIC) or len(data) < len(MAGIC) + SALT_BYTES:
        raise BackupError("La copia de datos sensibles no tiene un formato reconocido.")
    salt = data[len(MAGIC) : len(MAGIC) + SALT_BYTES]
    token = data[len(MAGIC) + SALT_BYTES :]
    try:
        inner = Fernet(_derive_key(password, salt, params or KDF_PARAMS)).decrypt(token)
    except (InvalidToken, ValueError):
        raise BackupError(_WRONG_PASSWORD) from None
    out: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(inner)) as zf:
            for info in zf.infolist():
                _check_name(info.filename)
                out[info.filename] = zf.read(info)
    except zipfile.BadZipFile:
        raise BackupError(_WRONG_PASSWORD) from None
    return out
