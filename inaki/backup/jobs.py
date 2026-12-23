"""Background export jobs of the daemon: one thread per job, state in JSON on disk.

``BackupJobs`` lives as long as the PROCESS (``run_daemon_mode`` creates it once, like
``RuntimeOverrides``): a ``/reload`` rebuilds the runtime around it and a running export
goes on. Its state is one JSON per job in ``<home>/backups/jobs/<id>.json``, inside the
output folder that every export excludes, so it never travels in a backup.

- **One at a time.** A second ``submit`` while a job is active is refused at once; the
  backup lock still excludes the CLI (the job then fails with that message).
- **Thread, not executor.** ``asyncio.run`` joins executor threads for up to 300 s at
  exit and systemd kills the unit at 30 s: the job runs in a DAEMON thread, cancelled
  cooperatively (``cancel`` / ``shutdown``) and joined with a bound.
- **Never lost in silence.** ``shutdown`` cancels, waits, and only then writes the job as
  ``interrupted``; a job a kill left ``queued``/``running`` is swept to ``interrupted`` by
  ``start``. Both stay listed and inspectable.
- **No secrets.** The password lives only in the worker's memory: the JSON and the logs
  carry names, sizes, states and the export's own messages, never a value.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol

from inaki.backup.domain import BACKUPS_DIRNAME, ExportPlan, ExportResult
from inaki.backup.lock import backup_lock
from inaki.backup.retention import BACKUP_NAME, expiry_of, purge_expired
from inaki.shared.errors import BackupCancelledError, BackupError, BackupInProgressError

logger = logging.getLogger(__name__)

JobState = Literal["queued", "running", "done", "failed", "cancelled", "interrupted"]
ACTIVE_STATES: frozenset[str] = frozenset({"queued", "running"})
JOB_ID = re.compile(r"^bk-[0-9a-f]{12}$")
JOBS_DIRNAME = "jobs"

_INTERRUPTED = "El daemon se detuvo durante la exportación: no quedó ninguna copia."
_UNEXPECTED = "Error inesperado durante la exportación ({kind}). Detalle en el log del daemon."


class Exporter(Protocol):
    def execute(
        self,
        plan: ExportPlan,
        *,
        password: str | None = ...,
        cancelled: Callable[[], bool] | None = ...,
    ) -> ExportResult: ...


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


@dataclass
class BackupJob:
    """One export as the operator sees it. Every field is JSON-safe."""

    id: str
    state: JobState
    created_at: str
    selection: dict[str, object]
    finished_at: str | None = None
    path: str | None = None
    size: int | None = None
    entries: int | None = None
    expires_at: str | None = None
    omissions: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> BackupJob:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})  # type: ignore[arg-type]


class JobStore:
    """``<id>.json`` files in one folder (0700), written atomically (temp + replace)."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    @property
    def folder(self) -> Path:
        return self._folder

    def save(self, job: BackupJob) -> None:
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self._folder / f"{job.id}.json"
        tmp = self._folder / f".{job.id}.json.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(job.to_dict(), handle, ensure_ascii=False, indent=2)
        os.replace(tmp, target)

    def get(self, job_id: str) -> BackupJob | None:
        """The job, or ``None`` for an id that is malformed, unknown or unreadable.

        The id is checked against ``JOB_ID`` BEFORE it becomes a path: it comes from a
        URL or a tool argument, and ``../`` must not reach another file.
        """
        if not JOB_ID.match(job_id):
            return None
        return self._read(self._folder / f"{job_id}.json")

    def all(self) -> list[BackupJob]:
        """Every readable job, the most recent first."""
        if not self._folder.is_dir():
            return []
        jobs = [
            job
            for entry in self._folder.glob("bk-*.json")
            if JOB_ID.match(entry.stem) and (job := self._read(entry)) is not None
        ]
        return sorted(jobs, key=lambda job: job.created_at, reverse=True)

    def delete(self, job_id: str) -> None:
        if JOB_ID.match(job_id):
            (self._folder / f"{job_id}.json").unlink(missing_ok=True)

    def _read(self, path: Path) -> BackupJob | None:
        try:
            if path.is_symlink():
                return None
            return BackupJob.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as exc:
            if path.exists():
                logger.warning("Job de backup ilegible %s (%s): se ignora", path.name, exc)
            return None


@dataclass
class _Active:
    job: BackupJob
    cancel: threading.Event
    thread: threading.Thread


class BackupJobs:
    """The daemon's export jobs. Thread-safe; see the module docstring.

    Args:
        home: The instance home (the lock and ``<home>/backups`` hang from it).
        exporter: ``ExportBackupUseCase`` (or a fake in tests).
        clock: Injectable "now" (UTC).
        thread_factory: Injectable ``threading.Thread`` (tests run the worker inline).
    """

    def __init__(
        self,
        home: Path,
        exporter: Exporter,
        *,
        clock: Callable[[], datetime] = _utcnow,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ) -> None:
        self._home = home.resolve()
        # Resolved like ``build_export_plan`` resolves the plan's folder: a ``backups`` that
        # is a symlink (to an external drive) must still match the paths jobs record.
        self._output_dir = (self._home / BACKUPS_DIRNAME).resolve()
        self._store = JobStore(self._output_dir / JOBS_DIRNAME)
        self._exporter = exporter
        self._clock = clock
        self._thread_factory = thread_factory
        self._lock = threading.Lock()
        self._active: _Active | None = None
        self._stopping = False
        self._closed = False

    @property
    def output_dir(self) -> Path:
        return self._output_dir

    # -- lifecycle ------------------------------------------------------------------

    def start(self) -> list[BackupJob]:
        """Sweeps what a killed process left active to ``interrupted``; returns those jobs.

        Runs once, when the process starts, before any ``submit``. Never fails the start:
        a job it cannot rewrite is logged at ERROR and stays as it was on disk.
        """
        swept: list[BackupJob] = []
        with self._lock:
            for job in self._store.all():
                if job.active:
                    job.state = "interrupted"
                    job.finished_at = _iso(self._clock())
                    job.error = _INTERRUPTED
                    self._save(job)
                    swept.append(job)
        if swept:
            logger.warning(
                "Backup: %d exportación(es) quedaron interrumpidas por un reinicio", len(swept)
            )
        return swept

    def shutdown(self, timeout: float = 10.0) -> None:
        """Cancels the active job, waits up to ``timeout`` s, then closes the manager.

        A worker that stops in time writes its own state (``interrupted``); one still
        inside a ``VACUUM INTO`` is written ``interrupted`` here, after the wait, and can no
        longer write anything (the process is exiting: its thread is a daemon).
        """
        with self._lock:
            self._stopping = True
            active = self._active
        if active is not None:
            active.cancel.set()
            active.thread.join(timeout)
        with self._lock:
            self._closed = True
            # By the job's state, not the thread's liveness: a worker that already wrote
            # ``done`` can still be alive (logging) when the wait ends.
            if active is not None and active.job.state in ACTIVE_STATES:
                job = active.job
                job.state = "interrupted"
                job.finished_at = _iso(self._clock())
                job.error = _INTERRUPTED
                self._save(job)
                logger.warning("Backup: la exportación %s no terminó a tiempo al parar", job.id)

    # -- operations -----------------------------------------------------------------

    def submit(
        self, plan: ExportPlan, *, password: str | None = None, retention_days: int = 0
    ) -> BackupJob:
        """Starts exporting ``plan`` in the background; returns the queued job at once.

        Raises ``BackupInProgressError`` when a job is already active, and
        ``BackupError`` when the manager is shutting down.
        """
        with self._lock:
            if self._closed or self._stopping:
                raise BackupError("El daemon se está deteniendo: no se aceptan exportaciones.")
            if self._active is not None:
                raise BackupInProgressError(
                    f"Ya hay una exportación en curso ({self._active.job.id}). "
                    "Esperá a que termine o cancelala."
                )
            # Probe the lock an export (or import) from the CLI may hold: refused now, not
            # accepted and failed a moment later. Released at once; the export takes it.
            with backup_lock(self._home):
                pass
            job = BackupJob(
                id=f"bk-{secrets.token_hex(6)}",
                state="queued",
                created_at=_iso(self._clock()),
                selection=plan.selection.to_manifest(),
            )
            self._save(job)
            cancel = threading.Event()
            thread = self._thread_factory(
                target=self._run,
                args=(job, plan, password, cancel, retention_days),
                name=f"backup-{job.id}",
                daemon=True,
            )
            self._active = _Active(job, cancel, thread)
            snapshot = replace(job)
        logger.info("Backup: exportación %s encolada", job.id)
        thread.start()
        return snapshot

    def get(self, job_id: str) -> BackupJob | None:
        with self._lock:
            if self._active is not None and self._active.job.id == job_id:
                return replace(self._active.job)
        return self._store.get(job_id)

    def all_jobs(self) -> list[BackupJob]:
        with self._lock:
            active = replace(self._active.job) if self._active is not None else None
        jobs = [job for job in self._store.all() if active is None or job.id != active.id]
        return ([active] if active is not None else []) + jobs

    def cancel(self, job_id: str) -> BackupJob:
        """Asks the active job to stop; returns it (still ``running`` until it stops)."""
        with self._lock:
            if self._active is not None and self._active.job.id == job_id:
                self._active.cancel.set()
                return replace(self._active.job)
        job = self._store.get(job_id)
        if job is None:
            raise BackupError(f"No existe la exportación {job_id}.")
        raise BackupError(f"La exportación {job_id} ya terminó ({job.state}): no hay qué cancelar.")

    def file_of(self, job_id: str) -> Path | None:
        """The ZIP of a finished job, if it is still there and is what the job recorded.

        The path comes from the job's JSON, never from the caller, and is only served when
        it is a regular file (not a symlink) with a backup name directly inside the
        output folder. ``None`` covers unknown, unfinished and expired alike.
        """
        job = self.get(job_id)
        if job is None or job.state != "done" or not job.path:
            return None
        if job.expires_at is not None:
            try:
                if self._clock() >= datetime.fromisoformat(job.expires_at):
                    return None
            except ValueError:
                return None
        path = Path(job.path)
        if path.parent != self._output_dir or not BACKUP_NAME.match(path.name):
            return None
        if path.is_symlink() or not path.is_file():
            return None
        return path

    # -- worker ---------------------------------------------------------------------

    def _save(self, job: BackupJob) -> None:
        """Writes ``job``; the caller holds ``self._lock``. A write error is logged: the
        job's state in memory stays right and the export itself is not affected."""
        try:
            self._store.save(job)
        except OSError as exc:
            logger.error(
                "Backup: no pude guardar el estado de %s (%s): la lista de exportaciones "
                "no lo va a reflejar",
                job.id,
                exc.strerror or exc,
            )

    def _set(self, job: BackupJob, **changes: object) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(job, key, value)
            if not self._closed:
                self._save(job)
            # In the SAME critical section as the final state: a job seen as finished must
            # not still hold the slot (a cancel accepted, a new export refused).
            if not job.active and self._active is not None and self._active.job is job:
                self._active = None

    def _run(
        self,
        job: BackupJob,
        plan: ExportPlan,
        password: str | None,
        cancel: threading.Event,
        retention_days: int,
    ) -> None:
        self._set(job, state="running")
        changes: dict[str, object]
        try:
            self._purge(plan, retention_days)
            result = self._exporter.execute(plan, password=password, cancelled=cancel.is_set)
        except BackupCancelledError:
            with self._lock:
                stopping = self._stopping
            changes = (
                {"state": "interrupted", "error": _INTERRUPTED}
                if stopping
                else {"state": "cancelled", "error": "Cancelada a pedido: no quedó ninguna copia."}
            )
        except BackupError as exc:
            changes = {"state": "failed", "error": str(exc)}
        except Exception as exc:
            logger.error("Backup: la exportación %s falló", job.id, exc_info=True)
            changes = {"state": "failed", "error": _UNEXPECTED.format(kind=type(exc).__name__)}
        else:
            created = datetime.fromisoformat(job.created_at)
            expires = expiry_of(created, retention_days)
            changes = {
                "state": "done",
                "path": str(result.path),
                "size": result.size,
                "entries": result.entries,
                "expires_at": _iso(expires) if expires else None,
                "omissions": [{"what": o.what, "reason": o.reason} for o in result.omissions],
                "warnings": list(result.warnings),
            }
        finally:
            del password
        changes["finished_at"] = _iso(self._clock())
        self._set(job, **changes)
        logger.info("Backup: exportación %s → %s", job.id, job.state)

    def _purge(self, plan: ExportPlan, days: int) -> None:
        """Retention, before exporting: expired ZIPs and finished job records older than
        ``days``. Under the backup lock, released before the export takes it again."""
        if days <= 0 or plan.output_dir.resolve() != self._output_dir:
            return
        now = self._clock()
        with backup_lock(self._home):
            purge_expired(self._output_dir, days=days, now=now)
            limit = now.timestamp() - days * 86400
            for old in self._store.all():
                if old.active:
                    continue
                try:
                    created = datetime.fromisoformat(old.created_at).timestamp()
                except ValueError:
                    continue
                if created < limit:
                    self._store.delete(old.id)
