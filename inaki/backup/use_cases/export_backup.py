"""Packs an ``ExportPlan`` into a backup ZIP with its ``manifest.json``.

The plan comes resolved from the composition root (absolute paths read from the effective
config); this use case only snapshots, filters, redacts and writes. It is synchronous on
purpose: it is CPU and disk bound, and a caller in the daemon runs it in a thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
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
    ExportPlan,
    ExportResult,
    Omission,
)
from inaki.backup.files import walk
from inaki.backup.lock import backup_lock
from inaki.backup.redaction import parse_error_summary, redact_yaml
from inaki.backup.sqlite_snapshot import schema_of, snapshot
from inaki.shared.errors import BackupError

logger = logging.getLogger(__name__)

_SPACE_MARGIN = 1.1
_STAGING_PREFIX = ".staging-"
_CACHE_SKIPPED = "caché: se reconstruye en el destino (--include-caches para incluirla)"


def _home_tag(home: Path) -> str:
    """Short stable tag of a home, in the names of its temp files."""
    return hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:12]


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

    def execute(self, plan: ExportPlan) -> ExportResult:
        for tree in plan.trees:
            if tree.root.resolve() == plan.output_dir.resolve():
                raise BackupError(
                    f"La carpeta de salida {plan.output_dir} es una de las que se exportan "
                    f"({tree.arcname}): elegí otra, o la copia arrastraría los backups previos."
                )
        try:
            plan.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with backup_lock(plan.home):
                return self._export(plan)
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

    def _export(self, plan: ExportPlan) -> ExportResult:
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

        staging = Path(tempfile.mkdtemp(prefix=f"{_STAGING_PREFIX}{tag}-", dir=plan.output_dir))
        try:
            with BackupArchive(output, local.timetuple()[:6], tmp_tag=tag) as archive:
                for db in plan.databases:
                    if not self._wanted(db.tier, plan):
                        omissions.append(Omission(db.arcname, _CACHE_SKIPPED))
                        continue
                    dest = staging / f"{len(databases)}.db"
                    try:
                        notes = snapshot(db.path, dest, db.scrub)
                    except sqlite3.Error as exc:
                        raise BackupError(
                            f"No pude copiar la base '{db.kind}' ({db.path}): {exc}"
                        ) from exc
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
                        if self._pack(archive, name, path, rel in tree.redact_yaml, redacted):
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
                    if self._pack(archive, item.arcname, item.path, item.redact_yaml, redacted):
                        inventory.append(
                            {"arcname": item.arcname, "kind": item.kind, "tier": item.tier}
                        )
                    else:
                        warnings.append(f"No pude leer {item.path}: no se incluye")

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
                        "scope": "full",
                        "sensitive": False,
                        "caches": plan.include_caches,
                    },
                    "roots": plan.roots,
                    "databases": databases,
                    "redacted": redacted,
                    "omitted": [{"what": o.what, "reason": o.reason} for o in omissions],
                    "warnings": warnings,
                    "inventory": inventory,
                }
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

    def _pack(
        self,
        archive: BackupArchive,
        name: str,
        path: Path,
        redact: bool,
        redacted: list[dict[str, object]],
    ) -> bool:
        """Adds one file; ``False`` if it vanished or cannot be read (nothing was written).

        A file that disappears between the walk and the copy (a workspace the agent is
        writing) must not abort an export of gigabytes; it is reported instead.
        """
        try:
            if redact:
                self._add_redacted(archive, name, path, redacted)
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
    ) -> None:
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
            clean, removed = redact_yaml(text, self._is_secret)
        except Exception as exc:  # noqa: BLE001 — ruamel raises many unrelated types
            # Packing the file unredacted is never an option: it may carry credentials.
            # The parser's message is not shown: it quotes the file, credentials included.
            raise BackupError(
                f"No pude leer {path} como YAML para quitarle las credenciales: "
                f"{parse_error_summary(exc)}. Corregí el fichero y volvé a exportar."
            ) from exc
        archive.add_bytes(name, clean.encode("utf-8"))
        if removed:
            redacted.append({"arcname": name, "paths": removed})
