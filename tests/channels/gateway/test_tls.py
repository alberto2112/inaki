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

from inaki.channels.gateway.tls import (
    ensure_certificate,
    load_certificate,
    qr_content,
    cert_fingerprint,
    pin,
)


def _spki(cert: x509.Certificate) -> bytes:
    der = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).digest()


def test_generates_ec_p256_certificate_with_private_key_only_for_owner(
    tmp_path: Path,
) -> None:
    cert_path, key_path = ensure_certificate(tmp_path / "tls")

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    key = cert.public_key()
    assert isinstance(key, ec.EllipticCurvePublicKey)
    assert isinstance(key.curve, ec.SECP256R1)
    assert cert.issuer == cert.subject  # autofirmado
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    assert private_key.public_key().public_numbers() == key.public_numbers()  # type: ignore[union-attr]


def test_does_not_regenerate_if_already_exists(tmp_path: Path) -> None:
    cert_path, _ = ensure_certificate(tmp_path)
    before = cert_path.read_bytes()

    ensure_certificate(tmp_path)

    assert cert_path.read_bytes() == before


def test_load_without_certificate_is_none(tmp_path: Path) -> None:
    assert load_certificate(tmp_path) is None


def test_pin_is_unpadded_base64url_of_spki_sha256(tmp_path: Path) -> None:
    ensure_certificate(tmp_path)
    cert = load_certificate(tmp_path)
    assert cert is not None

    expected = base64.urlsafe_b64encode(_spki(cert)).rstrip(b"=").decode()
    assert pin(cert) == expected
    assert len(pin(cert)) == 43


def test_fingerprint_is_base32_of_first_10_bytes_in_groups_4_4_4_4(tmp_path: Path) -> None:
    ensure_certificate(tmp_path)
    cert = load_certificate(tmp_path)
    assert cert is not None

    raw = base64.b32encode(_spki(cert)[:10]).decode()
    assert cert_fingerprint(cert) == "-".join(raw[i : i + 4] for i in range(0, 16, 4))
    assert re.fullmatch(r"[A-Z2-7]{4}(-[A-Z2-7]{4}){3}", cert_fingerprint(cert))


def test_qr_content_with_and_without_pin() -> None:
    assert qr_content("ABCD-EFGH", "p1n") == "inaki://pair?token=ABCD-EFGH&pin=p1n"
    assert qr_content("ABCD-EFGH", None) == "ABCD-EFGH"


def test_previous_key_with_open_permissions_ends_up_0600(tmp_path: Path) -> None:
    import os

    (tmp_path / "key.pem").write_text("vieja")
    os.chmod(tmp_path / "key.pem", 0o644)

    _, key_path = ensure_certificate(tmp_path)

    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600


def test_certificate_without_its_key_does_not_count_as_certificate(tmp_path: Path) -> None:
    ensure_certificate(tmp_path)
    (tmp_path / "key.pem").unlink()

    # El próximo arranque regenerará los dos: un pin impreso ahora no serviría.
    assert load_certificate(tmp_path) is None


def test_qr_content_appends_the_encoded_address_after_token_and_pin() -> None:
    assert (
        qr_content("ABCD-EFGH", "p1n", "https://192.168.1.42:6510")
        == "inaki://pair?token=ABCD-EFGH&pin=p1n&addr=https%3A%2F%2F192.168.1.42%3A6510"
    )
    # Sin certificado no hay URI que extender: sigue siendo el token pelado.
    assert qr_content("ABCD-EFGH", None, "https://x:1") == "ABCD-EFGH"
