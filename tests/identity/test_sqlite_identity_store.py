"""Tests del almacén SQLite de identidad (SQLite real, sin mocks)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import TokenOrigin, RegistrationToken, generate_token
from inaki.identity.domain.user import User
from inaki.identity.settings import IdentitySettings
from inaki.kernel.domain.identity import UserRole
from inaki.shared.errors import (
    InvalidTokenError,
    UserNotFoundError,
    UserAlreadyExistsError,
)

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _store(path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(path / "identity.db")))


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return _store(tmp_path)


async def _register(
    store: SqliteIdentityStore, slug: str = "alberto", role: UserRole = UserRole.OPERATOR
) -> None:
    await store.create_user(User(id=slug, name=slug.title(), role=role, created_at=NOW))


def _token(
    user_id: str = "alberto",
    *,
    expires: datetime | None = None,
    source: TokenOrigin = TokenOrigin.INVITATION,
):
    generated = generate_token()
    return generated, RegistrationToken(
        sha256=generated.sha256,
        user_id=user_id,
        source=source,
        created_at=NOW,
        expires=expires or NOW + timedelta(hours=24),
    )


def _rows(path: Path, sql: str, *params: object) -> list[tuple]:
    with sqlite3.connect(path / "identity.db") as conn:
        return conn.execute(sql, params).fetchall()


async def test_duplicate_signup_fails(store: SqliteIdentityStore) -> None:
    await _register(store)
    with pytest.raises(UserAlreadyExistsError):
        await _register(store)
    assert len(await store.list_users()) == 1


async def test_single_pending_token(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _register(store)
    old, old_row = _token()
    new_value, new_row = _token()
    await store.issue_token(old_row)
    await store.issue_token(new_row)

    pending = _rows(
        tmp_path,
        "SELECT sha256 FROM tokens WHERE usado_en IS NULL AND invalidado_en IS NULL",
    )
    assert pending == [(new_value.sha256,)]
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(old.sha256, "telegram", "1", "tg", NOW)
    user, _ = await store.redeem_atomic(new_value.sha256, "telegram", "1", "tg", NOW)
    assert user.id == "alberto"


async def test_issue_for_missing_user_fails(store: SqliteIdentityStore) -> None:
    _, row = _token("nadie")
    with pytest.raises(UserNotFoundError):
        await store.issue_token(row)


async def test_expired_token_cannot_be_redeemed(store: SqliteIdentityStore) -> None:
    await _register(store)
    generated, row = _token(expires=NOW + timedelta(minutes=15))
    await store.issue_token(row)
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(
            generated.sha256, "telegram", "1", "tg", NOW + timedelta(minutes=16)
        )
    assert await store.resolver("telegram", "1") is None


async def test_used_token_cannot_be_redeemed_twice(store: SqliteIdentityStore) -> None:
    await _register(store)
    generated, row = _token()
    await store.issue_token(row)
    await store.redeem_atomic(generated.sha256, "telegram", "1", "tg", NOW)
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(generated.sha256, "gateway", "dev-9", "pixel", NOW)
    assert await store.resolver("gateway", "dev-9") is None


async def test_missing_token_cannot_be_redeemed(store: SqliteIdentityStore) -> None:
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(generate_token().sha256, "telegram", "1", "tg", NOW)


async def test_taken_link_does_not_consume_token(
    store: SqliteIdentityStore, tmp_path: Path
) -> None:
    await _register(store, "alberto")
    await _register(store, "ana", UserRole.GUEST)
    first, row1 = _token("alberto")
    await store.issue_token(row1)
    await store.redeem_atomic(first.sha256, "telegram", "1", "tg", NOW)

    second, row2 = _token("ana")
    await store.issue_token(row2)
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(second.sha256, "telegram", "1", "tg", NOW)

    assert _rows(tmp_path, "SELECT usado_en FROM tokens WHERE sha256 = ?", second.sha256) == [
        (None,)
    ]
    resolved_value = await store.resolver("telegram", "1")
    assert resolved_value is not None and resolved_value.user_id == "alberto"
    # El token sigue vigente y canjea en otra puerta.
    await store.redeem_atomic(second.sha256, "telegram", "2", "tg", NOW)


async def test_atomic_redemption_rollback(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _register(store)
    generated, row = _token()
    await store.issue_token(row)
    # Fuerza un fallo DESPUÉS de marcar el token usado: el INSERT del vínculo aborta.
    with sqlite3.connect(tmp_path / "identity.db") as conn:
        conn.execute(
            "CREATE TRIGGER falla_vinculo BEFORE INSERT ON vinculos "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
    with pytest.raises(sqlite3.Error):
        await store.redeem_atomic(generated.sha256, "telegram", "1", "tg", NOW)

    assert _rows(tmp_path, "SELECT usado_en FROM tokens WHERE sha256 = ?", generated.sha256) == [
        (None,)
    ]
    assert _rows(tmp_path, "SELECT COUNT(*) FROM vinculos") == [(0,)]


async def test_redemption_creates_link_and_resolves(store: SqliteIdentityStore) -> None:
    await store.create_user(
        User(
            id="ana",
            name="Ana",
            role=UserRole.GUEST,
            agents=frozenset({"dev", "general"}),
            created_at=NOW,
        )
    )
    generated, row = _token("ana")
    await store.issue_token(row)
    user, link = await store.redeem_atomic(
        generated.sha256, "telegram", "42", "Ana en Telegram", NOW
    )
    assert link.channel == "telegram" and link.relabeled_at is None
    assert user.agents == frozenset({"dev", "general"})

    resolved_value = await store.resolver("telegram", "42")
    assert resolved_value is not None
    assert (resolved_value.user_id, resolved_value.name, resolved_value.role) == (
        "ana",
        "Ana",
        UserRole.GUEST,
    )
    assert resolved_value.agents == ("dev", "general")
    assert [v.external_id for v in await store.list_links("ana")] == ["42"]

    await store.mark_relabeled("telegram", "42", NOW)
    assert (await store.list_links("ana"))[0].relabeled_at == NOW


async def test_revoked_does_not_resolve(store: SqliteIdentityStore) -> None:
    await _register(store)
    generated, row = _token()
    await store.issue_token(row)
    await store.redeem_atomic(generated.sha256, "telegram", "1", "tg", NOW)
    assert await store.resolver("telegram", "1") is not None

    await store.revoke_user("alberto", NOW)
    assert await store.resolver("telegram", "1") is None
    with pytest.raises(UserNotFoundError):
        await store.revoke_user("nadie", NOW)


async def test_token_of_revoked_user_cannot_be_redeemed(store: SqliteIdentityStore) -> None:
    await _register(store)
    generated, row = _token()
    await store.issue_token(row)
    await store.revoke_user("alberto", NOW)
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(generated.sha256, "telegram", "1", "tg", NOW)


async def test_resolution_without_cache_between_two_connections(tmp_path: Path) -> None:
    daemon = _store(tmp_path)
    cli = _store(tmp_path)  # otra instancia, otra conexión: el CLI con el daemon andando
    await _register(cli)
    generated, row = _token()
    await cli.issue_token(row)
    await daemon.redeem_atomic(generated.sha256, "telegram", "1", "tg", NOW)
    assert await daemon.resolver("telegram", "1") is not None

    await cli.revoke_user("alberto", NOW)
    assert await daemon.resolver("telegram", "1") is None


async def test_only_hash_on_disk(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _register(store)
    generated, row = _token()
    text = generated.display()
    await store.issue_token(row)
    await store.redeem_atomic(generated.sha256, "telegram", "1", "tg", NOW)

    files = [p for p in tmp_path.iterdir() if p.is_file()]
    assert files
    for file in files:
        raw = file.read_bytes()
        assert text.encode() not in raw
        assert text.replace("-", "").encode() not in raw
    assert _rows(tmp_path, "SELECT sha256 FROM tokens") == [(generated.sha256,)]


async def test_wal_pragmas_and_busy_timeout(store: SqliteIdentityStore, tmp_path: Path) -> None:
    await _register(store)
    assert _rows(tmp_path, "PRAGMA journal_mode") == [("wal",)]
    assert store.busy_timeout_ms > 0


async def test_redemption_with_naive_now_taken_as_utc(store: SqliteIdentityStore) -> None:
    """``ahora`` naive se interpreta como UTC, igual que al persistir (no TypeError)."""
    await _register(store, "ana", UserRole.GUEST)
    generated, row = _token("ana")
    await store.issue_token(row)

    user, _ = await store.redeem_atomic(
        generated.sha256, "telegram", "42", "Ana", NOW.replace(tzinfo=None)
    )

    assert user.id == "ana"


# ── métodos de gestión (PR2-U2) ─────────────────────────────────────────────


async def _link(store: SqliteIdentityStore, user: str, channel: str, external_id: str) -> None:
    _, row = _token(user)
    await store.issue_token(row)
    await store.redeem_atomic(row.sha256, channel, external_id, "etiqueta", NOW)


async def test_unlink_deletes_only_that_door(store: SqliteIdentityStore) -> None:
    await _register(store)
    await _link(store, "alberto", "telegram", "1")
    await _link(store, "alberto", "gateway", "tel")

    assert await store.unlink("telegram", "1") is True

    assert await store.resolver("telegram", "1") is None
    assert await store.resolver("gateway", "tel") is not None
    assert await store.unlink("telegram", "1") is False


async def test_rename_change_role_and_set_agents(store: SqliteIdentityStore) -> None:
    await _register(store, role=UserRole.GUEST)

    await store.rename_user("alberto", "Beto")
    await store.change_role("alberto", UserRole.OPERATOR)
    await store.set_agents("alberto", frozenset({"b", "a"}))

    user = await store.get_user("alberto")
    assert user is not None
    assert (user.name, user.role, user.agents) == (
        "Beto",
        UserRole.OPERATOR,
        frozenset({"a", "b"}),
    )
    await store.set_agents("alberto", None)
    user = await store.get_user("alberto")
    assert user is not None and user.agents is None


@pytest.mark.parametrize("operation", ["renombrar", "rol", "agentes"])
async def test_modify_missing_user_fails(store: SqliteIdentityStore, operation: str) -> None:
    with pytest.raises(UserNotFoundError):
        if operation == "renombrar":
            await store.rename_user("nadie", "X")
        elif operation == "rol":
            await store.change_role("nadie", UserRole.OPERATOR)
        else:
            await store.set_agents("nadie", None)


async def test_count_active_operators_excludes_revoked_and_guests(
    store: SqliteIdentityStore,
) -> None:
    assert await store.count_active_operators() == 0
    await _register(store, "alberto", UserRole.OPERATOR)
    await _register(store, "maria", UserRole.OPERATOR)
    await _register(store, "pepe", UserRole.GUEST)
    assert await store.count_active_operators() == 2

    await store.revoke_user("maria", NOW)

    assert await store.count_active_operators() == 1


async def test_pending_relabels_filters_exact(store: SqliteIdentityStore) -> None:
    await _register(store, "alberto")
    await _register(store, "maria")
    await _link(store, "alberto", "telegram", "1")
    await _link(store, "alberto", "telegram", "2")
    await _link(store, "maria", "telegram", "3")
    await store.mark_relabeled("telegram", "2", NOW)
    await store.revoke_user("maria", NOW)

    pending = await store.list_pending_relabel()

    # "2" ya está hecho; "3" es de un usuario revocado (no se reetiqueta).
    assert [(v.channel, v.external_id) for v in pending] == [("telegram", "1")]


async def test_identity_db_with_600_permissions(tmp_path: Path) -> None:
    """``identity.db`` guarda hashes de tokens de pocos bits: solo el dueño lo lee
    (misma convención 600 que las credenciales). Vale para el WAL también."""
    import stat

    path = tmp_path / "data" / "identity.db"
    store = _store(path.parent)
    await _register(store)

    # El -wal/-shm solo existen mientras hay conexiones abiertas: se miran si están.
    files = [path] + [
        f
        for f in (path.with_name("identity.db-wal"), path.with_name("identity.db-shm"))
        if f.exists()
    ]
    for file in files:
        assert stat.S_IMODE(file.stat().st_mode) == 0o600, file


async def test_existing_identity_db_is_fixed_to_600(tmp_path: Path) -> None:
    """Una instalación previa con 0644 se corrige al abrir."""
    import stat

    path = tmp_path / "identity.db"
    path.touch(mode=0o644)
    path.chmod(0o644)

    await _register(_store(tmp_path))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


_SPANISH_ROLES_SCHEMA = """
CREATE TABLE usuarios (
    id TEXT PRIMARY KEY, nombre TEXT NOT NULL,
    rol TEXT NOT NULL CHECK (rol IN ('operador', 'invitado')),
    agentes TEXT, creado_en TEXT NOT NULL, revocado_en TEXT
);
CREATE TABLE tokens (
    sha256 TEXT PRIMARY KEY, usuario_id TEXT NOT NULL REFERENCES usuarios(id),
    origen TEXT NOT NULL CHECK (origen IN ('invitacion', 'autoservicio')),
    creado_en TEXT NOT NULL, expira TEXT NOT NULL, usado_en TEXT, invalidado_en TEXT
);
CREATE TABLE vinculos (
    canal TEXT NOT NULL, id_externo TEXT NOT NULL,
    usuario_id TEXT NOT NULL REFERENCES usuarios(id),
    etiqueta TEXT NOT NULL DEFAULT '', creado_en TEXT NOT NULL, reetiquetado_en TEXT,
    PRIMARY KEY (canal, id_externo)
);
INSERT INTO usuarios VALUES ('ana', 'Ana', 'operador', NULL, '2026-01-01T00:00:00+00:00', NULL);
INSERT INTO usuarios VALUES ('bea', 'Bea', 'invitado', '["dev"]', '2026-01-01T00:00:00+00:00', NULL);
INSERT INTO vinculos VALUES ('telegram', '42', 'ana', '', '2026-01-01T00:00:00+00:00', NULL);
"""


async def test_migrates_spanish_roles_to_operator_guest(tmp_path: Path) -> None:
    with_ = sqlite3.connect(tmp_path / "identity.db")
    with_.executescript(_SPANISH_ROLES_SCHEMA)
    with_.close()

    store = _store(tmp_path)
    ana, bea = await store.get_user("ana"), await store.get_user("bea")
    assert ana is not None and ana.role is UserRole.OPERATOR
    assert bea is not None and bea.role is UserRole.GUEST
    assert [v.user_id for v in await store.list_links("ana")] == ["ana"]
    # El CHECK nuevo acepta los valores en inglés y la migración es idempotente.
    await _register(store, "carla", UserRole.GUEST)
    carla = await _store(tmp_path).get_user("carla")
    assert carla is not None and carla.role is UserRole.GUEST
    with_ = sqlite3.connect(tmp_path / "identity.db")
    assert with_.execute("PRAGMA foreign_key_check").fetchall() == []
    sql = with_.execute("SELECT sql FROM sqlite_master WHERE name = 'tokens'").fetchone()[0]
    assert "REFERENCES usuarios(id)" in sql
    with_.close()
