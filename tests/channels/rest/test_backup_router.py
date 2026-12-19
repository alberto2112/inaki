"""``/admin/backup``: start an export (the only door for a password) and download the ZIP."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from inaki.channels.rest.app import create_admin_app
from inaki.shared.errors import BackupError, BackupInProgressError

KEY = {"X-Admin-Key": "clave-test"}
PASSWORD = "secreto-largo-123"


class FakeBackup:
    def __init__(self, zip_path: Path) -> None:
        self.calls: list[tuple[dict[str, object], str | None]] = []
        self.zip_path = zip_path
        self.error: Exception | None = None

    async def export(
        self, fields: Mapping[str, object], *, password: str | None = None
    ) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        self.calls.append((dict(fields), password))
        return {"id": "bk-000000000001", "state": "queued"}

    def download(self, job_id: str) -> Path | None:
        return self.zip_path if job_id == "bk-000000000001" else None


@pytest.fixture
def backup(tmp_path: Path) -> FakeBackup:
    zip_path = tmp_path / "inaki-backup-pi-20261219-120000.zip"
    zip_path.write_bytes(b"PK\x03\x04zip")
    return FakeBackup(zip_path)


def _client(backup: FakeBackup | None) -> AsyncClient:
    app = create_admin_app(MagicMock(agents={}), admin_auth_key="clave-test", backup=backup)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_start_export_passes_selection_and_password_apart(backup: FakeBackup) -> None:
    async with _client(backup) as client:
        response = await client.post(
            "/admin/backup/exports", headers=KEY, json={"agents": ["bot"], "password": PASSWORD}
        )
    assert response.status_code == 202
    assert response.json() == {"id": "bk-000000000001", "state": "queued"}
    assert backup.calls == [({"agents": ["bot"]}, PASSWORD)]


async def test_an_empty_body_is_the_full_export_without_credentials(backup: FakeBackup) -> None:
    async with _client(backup) as client:
        response = await client.post("/admin/backup/exports", headers=KEY)
    assert response.status_code == 202
    assert backup.calls == [({}, None)]


@pytest.mark.parametrize(
    "content",
    [
        b"not json " + PASSWORD.encode(),
        b'["' + PASSWORD.encode() + b'"]',
        b'{"password": ["' + PASSWORD.encode() + b'"]}',
    ],
)
async def test_a_malformed_body_is_a_400_that_never_echoes_it(
    backup: FakeBackup, content: bytes
) -> None:
    async with _client(backup) as client:
        response = await client.post(
            "/admin/backup/exports",
            headers={**KEY, "Content-Type": "application/json"},
            content=content,
        )
    assert response.status_code == 400
    assert PASSWORD not in response.text
    assert backup.calls == []


@pytest.mark.parametrize(
    "error, status",
    [
        (BackupError("La contraseña debe tener al menos 8 caracteres."), 400),
        (BackupInProgressError("Ya hay una exportación en curso (bk-1)."), 409),
    ],
)
async def test_service_errors_map_to_status_codes(
    backup: FakeBackup, error: Exception, status: int
) -> None:
    backup.error = error
    async with _client(backup) as client:
        response = await client.post(
            "/admin/backup/exports", headers=KEY, json={"password": "corta"}
        )
    assert response.status_code == status
    assert response.json()["detail"] == str(error)
    assert "corta" not in response.text


async def test_download_serves_the_zip_as_an_attachment(backup: FakeBackup) -> None:
    async with _client(backup) as client:
        response = await client.get("/admin/backup/exports/bk-000000000001/download", headers=KEY)
    assert response.status_code == 200
    assert response.content == b"PK\x03\x04zip"
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert backup.zip_path.name in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"


async def test_download_of_anything_else_is_404(backup: FakeBackup) -> None:
    async with _client(backup) as client:
        for job_id in ("bk-000000000002", "..%2F..%2Fetc%2Fpasswd"):
            response = await client.get(f"/admin/backup/exports/{job_id}/download", headers=KEY)
            assert response.status_code == 404


async def test_every_endpoint_requires_the_admin_key(backup: FakeBackup) -> None:
    async with _client(backup) as client:
        assert (await client.post("/admin/backup/exports", json={})).status_code == 401
        download = await client.get("/admin/backup/exports/bk-000000000001/download")
        assert download.status_code == 401
    assert backup.calls == []


async def test_without_the_service_the_endpoints_answer_503() -> None:
    async with _client(None) as client:
        assert (await client.post("/admin/backup/exports", headers=KEY)).status_code == 503


async def test_the_page_is_served_without_the_key_and_uses_only_existing_surfaces(
    backup: FakeBackup,
) -> None:
    async with _client(backup) as client:
        response = await client.get("/admin/backup/ui")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    page = response.text
    for surface in ("/admin/tool/invoke", "/admin/backup/exports", "/admin/config/agents"):
        assert surface in page


def test_the_page_keeps_the_password_out_of_storage_and_urls() -> None:
    from importlib import resources

    page = resources.files("inaki.channels.rest").joinpath("static/backup.html").read_text()
    # The only thing it stores is the admin key, as the config page does.
    assert page.count("localStorage.setItem(") == 1
    assert "localStorage.setItem('inaki.adminKey'" in page
    # The download sends the key in a header: no key or password in a query string.
    assert "?key=" not in page and "password=" not in page
    assert "headers: authHeaders()" in page
