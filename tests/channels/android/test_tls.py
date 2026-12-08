"""Certificado autofirmado del listener y su pin (contrato ``tls-pin-contract``)."""

from __future__ import annotations

import base64
import hashlib
import re
import stat
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from inaki.channels.android.tls import (
    asegurar_certificado,
    cargar_certificado,
    contenido_qr,
    huella,
    pin,
)


def _spki(cert: x509.Certificate) -> bytes:
    der = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).digest()


def test_genera_un_certificado_ec_p256_con_la_clave_privada_solo_para_el_dueno(
    tmp_path: Path,
) -> None:
    cert_path, key_path = asegurar_certificado(tmp_path / "tls")

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    clave = cert.public_key()
    assert isinstance(clave, ec.EllipticCurvePublicKey)
    assert isinstance(clave.curve, ec.SECP256R1)
    assert cert.issuer == cert.subject  # autofirmado
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    privada = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    assert privada.public_key().public_numbers() == clave.public_numbers()  # type: ignore[union-attr]


def test_no_regenera_si_ya_existe(tmp_path: Path) -> None:
    cert_path, _ = asegurar_certificado(tmp_path)
    antes = cert_path.read_bytes()

    asegurar_certificado(tmp_path)

    assert cert_path.read_bytes() == antes


def test_cargar_sin_certificado_es_none(tmp_path: Path) -> None:
    assert cargar_certificado(tmp_path) is None


def test_pin_es_base64url_sin_relleno_del_sha256_del_spki(tmp_path: Path) -> None:
    asegurar_certificado(tmp_path)
    cert = cargar_certificado(tmp_path)
    assert cert is not None

    esperado = base64.urlsafe_b64encode(_spki(cert)).rstrip(b"=").decode()
    assert pin(cert) == esperado
    assert len(pin(cert)) == 43


def test_huella_es_base32_de_los_primeros_10_bytes_en_grupos_4_4_4_4(tmp_path: Path) -> None:
    asegurar_certificado(tmp_path)
    cert = cargar_certificado(tmp_path)
    assert cert is not None

    crudo = base64.b32encode(_spki(cert)[:10]).decode()
    assert huella(cert) == "-".join(crudo[i : i + 4] for i in range(0, 16, 4))
    assert re.fullmatch(r"[A-Z2-7]{4}(-[A-Z2-7]{4}){3}", huella(cert))


def test_contenido_qr_con_pin_y_sin_pin() -> None:
    assert contenido_qr("ABCD-EFGH", "p1n") == "inaki://pair?token=ABCD-EFGH&pin=p1n"
    assert contenido_qr("ABCD-EFGH", None) == "ABCD-EFGH"


def test_una_clave_previa_con_permisos_abiertos_queda_en_0600(tmp_path: Path) -> None:
    import os

    (tmp_path / "key.pem").write_text("vieja")
    os.chmod(tmp_path / "key.pem", 0o644)

    _, key_path = asegurar_certificado(tmp_path)

    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600


def test_un_certificado_sin_su_clave_no_cuenta_como_certificado(tmp_path: Path) -> None:
    asegurar_certificado(tmp_path)
    (tmp_path / "key.pem").unlink()

    # El próximo arranque regenerará los dos: un pin impreso ahora no serviría.
    assert cargar_certificado(tmp_path) is None
