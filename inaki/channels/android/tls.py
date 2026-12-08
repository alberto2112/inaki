"""Certificado TLS autofirmado del listener ``/v1`` y su pin para la app.

La app no confía en una CA: el QR de emparejamiento lleva el SHA-256 del SPKI del
certificado (el pin) y la app acepta exactamente esa clave. Regenerar la clave cambia el
pin y obliga a re-emparejar cada dispositivo, así que el certificado se crea UNA vez (al
primer arranque del canal) y se reutiliza.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

CERT = "cert.pem"
CLAVE = "key.pem"
_VALIDEZ = dt.timedelta(days=100 * 365)
"""Larga a propósito: en modo pin la app no mira fechas."""


def asegurar_certificado(directorio: Path) -> tuple[Path, Path]:
    """Rutas ``(cert, clave)`` del listener; las genera (EC P-256) si todavía no existen."""
    cert_path, clave_path = directorio / CERT, directorio / CLAVE
    if cert_path.exists() and clave_path.exists():
        return cert_path, clave_path
    directorio.mkdir(parents=True, exist_ok=True)
    clave = ec.generate_private_key(ec.SECP256R1())
    nombre = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "inaki-android")])
    ahora = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(nombre)
        .issuer_name(nombre)
        .public_key(clave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ahora - dt.timedelta(days=1))
        .not_valid_after(ahora + _VALIDEZ)
        .sign(clave, hashes.SHA256())
    )
    pem_clave = clave.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # La clave nace 0600: nunca existe legible para otros, ni un instante.
    # Una clave previa (sin su certificado) se reescribe, y ``open`` solo aplica el modo al
    # crear: ``fchmod`` lo fija también entonces, antes de escribir la clave nueva.
    fd = os.open(clave_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem_clave)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, clave_path


def cargar_certificado(directorio: Path) -> x509.Certificate | None:
    """El certificado del listener, o ``None`` si el canal todavía no arrancó nunca.

    Un certificado sin su clave tampoco cuenta: el próximo arranque regenera los dos y un
    pin impreso ahora dejaría de servir.
    """
    cert_path = directorio / CERT
    if not (cert_path.exists() and (directorio / CLAVE).exists()):
        return None
    return x509.load_pem_x509_certificate(cert_path.read_bytes())


def _spki_sha256(cert: x509.Certificate) -> bytes:
    der = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).digest()


def pin(cert: x509.Certificate) -> str:
    """``base64url`` sin relleno del SHA-256 del SPKI (43 caracteres): va en el QR."""
    return base64.urlsafe_b64encode(_spki_sha256(cert)).rstrip(b"=").decode("ascii")


def huella(cert: x509.Certificate) -> str:
    """Huella para personas: base32 de los 10 primeros bytes del pin, ``XXXX-XXXX-XXXX-XXXX``."""
    crudo = base64.b32encode(_spki_sha256(cert)[:10]).decode("ascii")
    return "-".join(crudo[i : i + 4] for i in range(0, len(crudo), 4))


def contenido_qr(token: str, pin_spki: str | None) -> str:
    """Texto del QR: ``inaki://pair?...`` con pin, o el token pelado si no hay certificado."""
    if pin_spki is None:
        return token
    return f"inaki://pair?token={token}&pin={pin_spki}"
