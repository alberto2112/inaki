"""Packs an ``ExportPlan`` into a backup ZIP with its ``manifest.json``.

The plan comes resolved from the composition root (absolute paths read from the effective
config); this use case only snapshots, filters, redacts and writes. It is synchronous on
purpose: it is CPU and disk bound, and a caller in the daemon runs it in a thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from inaki.backup.archive import BackupArchive, SourceUnavailable
from inaki.backup.domain import (
    FORMAT_VERSION,
    MANIFEST_NAME,
    DatabaseSource,
    ExportPlan,
    ExportResult,
    Omission,
)
from inaki.backup.files import is_junk, under_any, walk
from inaki.backup.lock import backup_lock
from inaki.backup.redaction import parse_error_summary, redact_yaml_with_values
from inaki.backup.slicing import closure, cut, write_selection
from inaki.backup.sqlite_snapshot import _vacuum_into, schema_of, snapshot
from inaki.backup.vault import MAX_INNER_BYTES, seal
from inaki.shared.errors import BackupCancelledError, BackupError

logger = logging.getLogger(__name__)

_SPACE_MARGIN = 1.1
_STAGING_PREFIX = ".staging-"
_CACHE_SKIPPED = "caché: se reconstruye en el destino (--include-caches para incluirla)"
_VAULT_NAME = "secrets.enc"
_SECRETS_JSON = "config/secrets.json"
_SENSITIVE = "sensible"
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def _id_order(value: str) -> tuple[int, str]:
    return (int(value), "") if value.isdigit() else (1 << 62, value)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _home_tag(home: Path) -> str:
    """Short stable tag of a home, in the names of its temp files."""
    return hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:12]


def _check(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise BackupCancelledError("Exportación cancelada.")


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class ExportBackupUseCase:
    """Builds ``inaki-backup-<host>-<timestamp>.zip`` from a plan.

    Args:
        is_secret: Predicate over a dotted config path (``providers.groq.api_key``): the
            single redaction policy of ``inaki.config``, injected by the wiring.
        clock: Injectable "now" (UTC) for the file name and manifest.
    """

    def __init__(
        self,
        is_secret: Callable[[str], bool],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._is_secret = is_secret
        self._clock = clock

    def execute(
        self,
        plan: ExportPlan,
        *,
        password: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> ExportResult:
        """Exports ``plan``.

        A selection with a subset of main agents cuts every shared database to them (see
        ``inaki.backup.slicing``). With the sensitive tier selected, ``password`` is
        required: everything sensitive goes into ``secrets.enc``, encrypted with it, and
        the rest of the ZIP is the same as without the tier. The password is never logged
        nor written anywhere but into the key derivation.

        ``cancelled`` (a daemon job) is polled between databases and entries and on every
        1 MiB written: once true, the export raises ``BackupCancelledError`` and leaves no
        ZIP. A ``VACUUM INTO`` in progress finishes first: SQLite has no checkpoint inside it.
        """
        if plan.selection.sensitive and not password:
            raise BackupError("Los datos sensibles necesitan una contraseña para cifrarlos.")
        for tree in plan.trees:
            if tree.root.resolve() == plan.output_dir.resolve():
                raise BackupError(
                    f"La carpeta de salida {plan.output_dir} es una de las que se exportan "
                    f"({tree.arcname}): elegí otra, o la copia arrastraría los backups previos."
                )
        try:
            plan.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with backup_lock(plan.home):
                return self._export(
                    plan,
                    password if plan.selection.sensitive else None,
                    cancelled or (lambda: False),
                )
        except OSError as exc:
            # ``str(OSError)`` is the errno text and the path: no file contents.
            raise BackupError(f"Error de disco durante la exportación: {exc}") from exc

    # ------------------------------------------------------------------

    def _excluded(self, plan: ExportPlan) -> tuple[Path, ...]:
        return (*plan.protected, plan.output_dir)

    def _clean_leftovers(self, output_dir: Path, tag: str) -> None:
        """Removes what a killed export OF THIS HOME left: its staging folder (raw,
        UNSCRUBBED database snapshots) and its temp ZIP.

        Both names carry the home's ``tag``, and this runs under that home's lock, so no
        live export owns them. Another instance writing to the same folder (a shared USB
        drive) has its own tag and lock: its files are never touched.
        """
        for entry in output_dir.iterdir():
            if entry.is_symlink():
                continue
            if entry.name.startswith(f"{_STAGING_PREFIX}{tag}-") and entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
                logger.info("Restos de una exportación interrumpida borrados: %s", entry.name)
            elif (
                entry.name.startswith(".inaki-backup-")
                and entry.name.endswith(f".{tag}.tmp")
                and entry.is_file()
            ):
                entry.unlink(missing_ok=True)
                logger.info("Restos de una exportación interrumpida borrados: %s", entry.name)

    def _wanted(self, tier: str, plan: ExportPlan) -> bool:
        return tier == "data" or (tier == "cache" and plan.include_caches)

    def _check_space(self, plan: ExportPlan) -> None:
        # Worst case: each database twice (raw snapshot + scrubbed copy) plus the ZIP,
        # stored uncompressed. Pessimistic on purpose: the Pi runs on an SD card.
        needed = 0
        for db in plan.databases:
            if self._wanted(db.tier, plan):
                wal = db.path.with_name(db.path.name + "-wal")
                needed += 3 * (_size(db.path) + _size(wal))
        exported = {db.path for db in plan.databases}
        for db in plan.closure_sources:
            if db.path not in exported:  # read for its closures only: one raw copy
                needed += _size(db.path) + _size(db.path.with_name(db.path.name + "-wal"))
        for tree in plan.trees:
            if self._wanted(tree.tier, plan):
                needed += sum(_size(p) for p, _ in walk(tree.root, self._excluded(plan)) if p)
        for item in plan.files:
            if self._wanted(item.tier, plan):
                needed += _size(item.path)
        free = shutil.disk_usage(plan.output_dir).free
        if free < needed * _SPACE_MARGIN:
            raise BackupError(
                f"No hay espacio suficiente en {plan.output_dir}: hacen falta unos "
                f"{needed * _SPACE_MARGIN / 1e6:.0f} MB y quedan {free / 1e6:.0f} MB libres. "
                "Liberá espacio o elegí otra carpeta de salida."
            )

    def _export(
        self, plan: ExportPlan, password: str | None, cancelled: Callable[[], bool]
    ) -> ExportResult:
        started = time.monotonic()
        tag = _home_tag(plan.home)
        self._clean_leftovers(plan.output_dir, tag)
        self._check_space(plan)
        now = self._clock()
        # Local time in the name: it is what the operator reads in a file listing. The
        # manifest carries the exact instant with its offset.
        local = now.astimezone()
        stem = f"inaki-backup-{plan.host}-{local:%Y%m%d-%H%M%S}"
        output = plan.output_dir / f"{stem}.zip"
        counter = 1
        while output.exists():  # two exports in the same second
            counter += 1
            output = plan.output_dir / f"{stem}-{counter}.zip"

        omissions = list(plan.omissions)
        warnings = list(plan.warnings)
        inventory: list[dict[str, object]] = []
        databases: list[dict[str, object]] = []
        redacted: list[dict[str, object]] = []

        vault = password is not None
        vault_entries: dict[str, bytes] = {}
        secrets: dict[str, dict[str, object]] | None = {} if vault else None
        staging = Path(tempfile.mkdtemp(prefix=f"{_STAGING_PREFIX}{tag}-", dir=plan.output_dir))
        try:
            wanted: list[DatabaseSource] = []
            for db in plan.databases:
                if self._wanted(db.tier, plan):
                    wanted.append(db)
                else:
                    omissions.append(Omission(db.arcname, _CACHE_SKIPPED))
            # Phase 1: every database is snapshotted before any is cut, because what a
            # cut keeps in one file (identity users) depends on rows of others (history,
            # memories, gateway). Phase 2 reads those dependencies; phase 3 cuts and packs.
            raws = self._raw_snapshots(wanted, staging, cancelled)
            sel_db = staging / "selection.db"
            write_selection(sel_db, plan.agents, ())
            paths: set[str] = set()
            if plan.cutting or plan.referenced_roots:
                users = set(plan.known_users)
                exported = {db.path: index for index, db in enumerate(wanted)}
                for db in plan.closure_sources:
                    _check(cancelled)
                    index = exported.get(db.path)
                    names = {"users"} if plan.cutting else set()
                    if index is not None:
                        # Only what travels names files and reports: a history left out
                        # brings no attachments, a scheduler left out reports no tasks.
                        assert db.spec is not None
                        names |= {q.name for q in db.spec.closures if q.label}
                        if plan.referenced_roots:
                            names.add("paths")
                    if not names:
                        continue
                    if index is not None:
                        found = self._closure(raws[index], db, sel_db, omissions, names)
                    else:
                        raw = staging / f"closure-{len(raws)}-{db.kind}.raw"
                        self._raw_snapshot(db, raw)
                        try:
                            found = self._closure(raw, db, sel_db, omissions, names)
                        finally:
                            raw.unlink(missing_ok=True)
                    users |= found.get("users", set())
                    paths |= found.get("paths", set())
                sel_db.unlink()
                write_selection(sel_db, plan.agents, users)

            with BackupArchive(
                output, local.timetuple()[:6], tmp_tag=tag, cancelled=cancelled
            ) as archive:
                for index, db in enumerate(wanted):
                    archive.check_cancelled()
                    dest = staging / f"{index}.db"
                    sensitive_dest = staging / f"{index}.sensitive.db" if vault else None
                    try:
                        notes = self._snapshot(
                            db, dest, raws.get(index), sel_db, plan.cutting, sensitive_dest
                        )
                    except sqlite3.Error as exc:
                        raise BackupError(
                            f"No pude copiar la base '{db.kind}' ({db.path}): {exc}"
                        ) from exc
                    if sensitive_dest is not None and sensitive_dest.is_file():
                        stem = db.arcname.removesuffix(".db")
                        vault_entries[f"{stem}.sensitive.db"] = sensitive_dest.read_bytes()
                        sensitive_dest.unlink()
                    if vault:
                        # Those rows are inside the vault: they travel, encrypted.
                        notes = [(what, why) for what, why in notes if why != _SENSITIVE]
                    archive.add_file(db.arcname, dest)
                    databases.append(
                        {
                            "kind": db.kind,
                            "arcname": db.arcname,
                            "source": str(db.path),
                            "tier": db.tier,
                            "schema": schema_of(dest),
                        }
                    )
                    omissions.extend(
                        Omission(what=f"{db.kind}: {what}", reason=reason) for what, reason in notes
                    )
                    inventory.append({"arcname": db.arcname, "kind": db.kind, "tier": db.tier})
                    dest.unlink()

                for tree in plan.trees:
                    if not self._wanted(tree.tier, plan):
                        omissions.append(Omission(tree.arcname, _CACHE_SKIPPED))
                        continue
                    unreadable: list[Path] = []
                    for path, rel in walk(tree.root, self._excluded(plan), unreadable):
                        name = f"{tree.arcname}/{rel}"
                        if path is None:
                            warnings.append(f"Enlace simbólico no incluido: {tree.root / rel}")
                            continue
                        if self._pack(
                            archive, name, path, rel in tree.redact_yaml, redacted, secrets
                        ):
                            inventory.append(
                                {"arcname": name, "kind": tree.kind, "tier": tree.tier}
                            )
                        else:
                            warnings.append(f"No pude leer {path}: no se incluye")
                    warnings.extend(
                        f"No pude leer la carpeta {folder}: su contenido no se incluye"
                        for folder in unreadable
                    )

                for item in plan.files:
                    if not self._wanted(item.tier, plan):
                        continue
                    if self._pack(
                        archive, item.arcname, item.path, item.redact_yaml, redacted, secrets
                    ):
                        inventory.append(
                            {"arcname": item.arcname, "kind": item.kind, "tier": item.tier}
                        )
                    else:
                        warnings.append(f"No pude leer {item.path}: no se incluye")

                self._pack_referenced(archive, plan, paths, inventory, warnings)

                vault_block: dict[str, object] | None = None
                if vault:
                    assert password is not None and secrets is not None
                    self._collect_sensitive(plan, vault_entries, warnings, staging)
                    if secrets:
                        vault_entries[_SECRETS_JSON] = json.dumps(
                            secrets, ensure_ascii=False, indent=2, default=str
                        ).encode("utf-8")
                    sealed, vault_block = seal(vault_entries, password)
                    archive.add_bytes(_VAULT_NAME, sealed)
                    inventory.append({"arcname": _VAULT_NAME, "kind": "vault", "tier": "sensitive"})
                else:
                    omissions += [Omission(src.what, src.reason) for src in plan.sensitive]

                for entry in inventory:
                    size, digest = archive.digests[str(entry["arcname"])]
                    entry["size"] = size
                    entry["sha256"] = digest

                manifest = {
                    "format_version": FORMAT_VERSION,
                    "inaki_version": plan.inaki_version,
                    "created_at": now.isoformat(),
                    "source": {
                        "host": plan.host,
                        "platform": platform.platform(),
                        "python": platform.python_version(),
                        "sqlite": sqlite3.sqlite_version,
                    },
                    "selection": {
                        **plan.selection.to_manifest(),
                        "caches": plan.include_caches,
                        "sensitive": vault,
                    },
                    "roots": plan.roots,
                    "databases": databases,
                    "redacted": redacted,
                    "omitted": [{"what": o.what, "reason": o.reason} for o in omissions],
                    "warnings": warnings,
                    "inventory": inventory,
                }
                if vault_block is not None:
                    manifest["vault"] = vault_block
                archive.add_bytes(
                    MANIFEST_NAME,
                    json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"),
                )
                entries = len(archive.digests)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        size = output.stat().st_size
        logger.info(
            "Backup exportado: %s (%d entradas, %d bytes, %.1fs)",
            output.name,
            entries,
            size,
            time.monotonic() - started,
        )
        return ExportResult(
            path=output, size=size, entries=entries, omissions=omissions, warnings=warnings
        )

    def _raw_snapshot(self, db: DatabaseSource, raw: Path) -> None:
        try:
            _vacuum_into(db.path, raw)
        except sqlite3.Error as exc:
            raise BackupError(f"No pude copiar la base '{db.kind}' ({db.path}): {exc}") from exc

    def _raw_snapshots(
        self, wanted: list[DatabaseSource], staging: Path, cancelled: Callable[[], bool]
    ) -> dict[int, Path]:
        """Consistent raw copies (``VACUUM INTO``) of every database that has a spec."""
        raws: dict[int, Path] = {}
        for index, db in enumerate(wanted):
            if db.spec is None:
                continue
            _check(cancelled)
            raw = staging / f"{index}.raw"
            self._raw_snapshot(db, raw)
            raws[index] = raw
        return raws

    def _closure(
        self,
        raw: Path,
        db: DatabaseSource,
        sel_db: Path,
        omissions: list[Omission],
        names: set[str],
    ) -> dict[str, set[str]]:
        """What the selected agents' rows of ``db`` name; labelled closures are reported."""
        assert db.spec is not None
        try:
            found = closure(raw, db.spec, sel_db, names)
        except sqlite3.Error as exc:
            raise BackupError(f"No pude leer la base '{db.kind}' ({db.path}): {exc}") from exc
        for query in db.spec.closures:
            values = sorted(found.get(query.name, set()), key=_id_order)
            if query.label and values:
                text = query.label.format(n=len(values), ids=", ".join(values))
                omissions.append(Omission(f"{db.kind}: {text}", "otro agente"))
        return found

    def _snapshot(
        self,
        db: DatabaseSource,
        dest: Path,
        raw: Path | None,
        sel_db: Path,
        cutting: bool,
        sensitive_dest: Path | None,
    ) -> list[tuple[str, str]]:
        """Applies the database's spec to its raw snapshot (none: the snapshot is the copy)."""
        if db.spec is None or raw is None:
            return snapshot(db.path, dest)
        try:
            return cut(raw, dest, db.spec, sel_db, cutting=cutting, sensitive_dest=sensitive_dest)
        finally:
            raw.unlink(missing_ok=True)

    def _pack_referenced(
        self,
        archive: BackupArchive,
        plan: ExportPlan,
        paths: set[str],
        inventory: list[dict[str, object]],
        warnings: list[str],
    ) -> None:
        """Packs the files of a ``referenced`` workspace that the kept rows name.

        A path read from a row is untrusted: it must be absolute, not a symlink, resolve
        to a regular file under the workspace, and avoid what never travels. Anything else
        is skipped; files that no longer exist are counted once.
        """
        if not plan.referenced_roots:
            return
        missing = 0
        packed: set[str] = set()
        # Per root, what never travels from below it (an excluded entry above the root,
        # like the home containing a workspace, does not count: same rule as ``walk``).
        excluded = {
            root.root: [e for e in self._excluded(plan) if e != root.root and _within(e, root.root)]
            for root in plan.referenced_roots
        }

        for raw_path in sorted(paths):
            try:
                outcome = self._pack_one_referenced(archive, plan, Path(raw_path), excluded, packed)
            except (OSError, ValueError):
                continue  # an unusable path (too long, NUL byte): a row is untrusted
            if outcome == "missing":
                missing += 1
            elif outcome is not None:
                inventory.append({"arcname": outcome, "kind": "workspace", "tier": "data"})
        if missing:
            warnings.append(
                f"{missing} fichero(s) que el historial menciona ya no existen en el workspace"
            )

    def _pack_one_referenced(
        self,
        archive: BackupArchive,
        plan: ExportPlan,
        path: Path,
        excluded: dict[Path, list[Path]],
        packed: set[str],
    ) -> str | None:
        """Packs one row-named file; returns its arcname, ``"missing"`` or ``None`` (skipped)."""
        if not path.is_absolute():
            return None
        if not path.exists():
            inside = any(_within(path, root.root) for root in plan.referenced_roots)
            return "missing" if inside else None
        if path.is_symlink():
            return None
        # The real path decides: a row may name the workspace through a symlinked parent
        # (``/var`` → ``/private/var``), and ``..`` or a link inside the workspace must
        # not reach a file outside it. Protection is checked by FILE IDENTITY: on macOS
        # ``CONFIG/global.yaml`` opens ``config/global.yaml``.
        real = path.resolve()
        root = next((r for r in plan.referenced_roots if under_any(real, [r.root])), None)
        if root is None or not real.is_file():
            return None
        if under_any(real, excluded[root.root]):
            return None
        rel = self._relative_to_root(real, root.root)
        if rel is None or not rel.parts or any(is_junk(part) for part in rel.parts):
            return None
        name = f"{root.label}/{rel.as_posix()}"
        if name in packed:
            return None
        try:
            archive.add_file(name, real)
        except SourceUnavailable:
            return None
        packed.add(name)
        return name

    @staticmethod
    def _relative_to_root(real: Path, root: Path) -> Path | None:
        """``real`` relative to ``root``, found by identity (the spelling may differ)."""
        for depth, ancestor in enumerate((real, *real.parents)):
            try:
                same = ancestor == root or os.path.samefile(ancestor, root)
            except OSError:
                continue
            if same:
                return Path(*real.parts[len(real.parts) - depth :]) if depth else Path()
        return None

    def _collect_sensitive(
        self,
        plan: ExportPlan,
        entries: dict[str, bytes],
        warnings: list[str],
        staging: Path,
    ) -> None:
        """Reads every sensitive file and folder into the vault entries.

        Sizes are added up BEFORE reading anything: the vault is built in memory, and on a
        4 GB Pi a large extension state must fail with the cap message, not after loading
        it whole. An SQLite file (an extension's database) is copied with ``VACUUM INTO``,
        never byte by byte while it may be written, and its sidecars are not packed.
        """
        files: list[tuple[str, Path]] = []
        for src in plan.sensitive:
            if src.path.is_dir():
                for path, rel in walk(src.path):
                    if path is None:
                        warnings.append(f"Enlace simbólico no incluido: {src.path / rel}")
                    else:
                        files.append((f"{src.arcname}/{rel}", path))
            else:
                files.append((src.arcname, src.path))
        names = {path.name for _, path in files}
        files = [
            (arc, path)
            for arc, path in files
            if not any(
                path.name.endswith(suffix) and path.name.removesuffix(suffix) in names
                for suffix in _SQLITE_SIDECARS
            )
        ]
        total = sum(_size(path) for _, path in files) + sum(len(v) for v in entries.values())
        if total > MAX_INNER_BYTES:
            biggest = sorted(files, key=lambda item: _size(item[1]), reverse=True)[:3]
            raise BackupError(
                f"Los datos sensibles ocupan {total / 2**20:.0f} MiB y la copia cifrada admite "
                f"{MAX_INNER_BYTES // 2**20} MiB. Los más grandes: "
                + ", ".join(arc for arc, _ in biggest)
                + ". Exportá sin --include-sensitive o reducilos."
            )
        for index, (arc, path) in enumerate(files):
            try:
                with path.open("rb") as handle:
                    is_sqlite = handle.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
                if is_sqlite:
                    copy = staging / f"sensitive-{index}.db"
                    try:
                        _vacuum_into(path, copy)
                        entries[arc] = copy.read_bytes()
                    finally:
                        copy.unlink(missing_ok=True)
                else:
                    entries[arc] = path.read_bytes()
            except (OSError, sqlite3.Error):
                warnings.append(f"No pude leer {path}: no se incluye")

    def _pack(
        self,
        archive: BackupArchive,
        name: str,
        path: Path,
        redact: bool,
        redacted: list[dict[str, object]],
        secrets: dict[str, dict[str, object]] | None = None,
    ) -> bool:
        """Adds one file; ``False`` if it vanished or cannot be read (nothing was written).

        A file that disappears between the walk and the copy (a workspace the agent is
        writing) must not abort an export of gigabytes; it is reported instead.
        """
        try:
            if redact:
                self._add_redacted(archive, name, path, redacted, secrets)
            else:
                archive.add_file(name, path)
        except SourceUnavailable as exc:
            logger.info("Backup: fichero no legible, se omite (%s)", exc.path.name)
            return False
        return True

    def _add_redacted(
        self,
        archive: BackupArchive,
        name: str,
        path: Path,
        redacted: list[dict[str, object]],
        secrets: dict[str, dict[str, object]] | None = None,
    ) -> None:
        """Packs a YAML layer without its secret values; with the vault on, ``secrets``
        collects them per layer (they travel encrypted in ``config/secrets.json``)."""
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise BackupError(
                f"{path} no es texto UTF-8: no puedo quitarle las credenciales. "
                "Corregí el fichero y volvé a exportar."
            ) from exc
        except OSError as exc:
            raise SourceUnavailable(path, exc) from exc
        try:
            clean, values = redact_yaml_with_values(text, self._is_secret)
        except Exception as exc:  # noqa: BLE001 — ruamel raises many unrelated types
            # Packing the file unredacted is never an option: it may carry credentials.
            # The parser's message is not shown: it quotes the file, credentials included.
            raise BackupError(
                f"No pude leer {path} como YAML para quitarle las credenciales: "
                f"{parse_error_summary(exc)}. Corregí el fichero y volvé a exportar."
            ) from exc
        archive.add_bytes(name, clean.encode("utf-8"))
        if values:
            redacted.append({"arcname": name, "paths": list(values)})
            if secrets is not None:
                secrets[name] = values
