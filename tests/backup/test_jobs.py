"""``BackupJobs``: background exports with their state in JSON, cancel, shutdown, sweep."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.backup.domain import ExportPlan, ExportResult, Omission
from inaki.backup.jobs import BackupJob, BackupJobs, JobStore
from inaki.backup.selection import Selection
from inaki.shared.errors import BackupCancelledError, BackupError, BackupInProgressError

NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
PASSWORD = "correct horse battery"


def _plan(home: Path, **selection: object) -> ExportPlan:
    return ExportPlan(
        home=home.resolve(),
        output_dir=(home / "backups").resolve(),
        host="pi",
        inaki_version="9.9.9",
        roots={},
        selection=Selection(**selection),  # type: ignore[arg-type]
    )


class FakeExporter:
    """Writes a ZIP-named file; can block until released, fail, or obey cancellation."""

    def __init__(self, *, block: bool = False, error: Exception | None = None) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.block = block
        self.error = error
        self.ignore_cancel = False
        self.passwords: list[str | None] = []

    def execute(
        self,
        plan: ExportPlan,
        *,
        password: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> ExportResult:
        assert cancelled is not None
        self.passwords.append(password)
        self.started.set()
        while self.block and not self.release.wait(0.01):
            if cancelled() and not self.ignore_cancel:
                raise BackupCancelledError("Exportación cancelada.")
        if self.error is not None:
            raise self.error
        plan.output_dir.mkdir(parents=True, exist_ok=True)
        path = plan.output_dir / "inaki-backup-pi-20261219-120000.zip"
        path.write_bytes(b"PK")
        return ExportResult(path, 2, 1, [Omission("secret.key", "sensible")], ["aviso"])


def _jobs(home: Path, exporter: FakeExporter, clock: Callable[[], datetime] = lambda: NOW):
    return BackupJobs(home, exporter, clock=clock)


def _wait(jobs: BackupJobs, job_id: str) -> BackupJob:
    for _ in range(500):
        job = jobs.get(job_id)
        assert job is not None
        if not job.active:
            return job
        threading.Event().wait(0.01)
    raise AssertionError("the job never finished")


def test_a_job_runs_in_the_background_and_records_its_result(tmp_path: Path) -> None:
    jobs = _jobs(tmp_path, FakeExporter())

    queued = jobs.submit(_plan(tmp_path, agents=frozenset({"bot"})), retention_days=7)
    assert queued.state == "queued"
    assert queued.id.startswith("bk-")
    done = _wait(jobs, queued.id)

    assert done.state == "done"
    assert done.path == str(tmp_path.resolve() / "backups" / "inaki-backup-pi-20261219-120000.zip")
    assert (done.size, done.entries) == (2, 1)
    assert done.expires_at == (NOW + timedelta(days=7)).isoformat(timespec="seconds")
    assert done.omissions == [{"what": "secret.key", "reason": "sensible"}]
    assert done.selection["agents"] == ["bot"]
    stored = json.loads((tmp_path / "backups" / "jobs" / f"{done.id}.json").read_text())
    assert stored["state"] == "done"
    assert (
        oct((tmp_path / "backups" / "jobs" / f"{done.id}.json").stat().st_mode & 0o777) == "0o600"
    )
    assert jobs.file_of(done.id) == Path(done.path)


def test_without_retention_a_job_does_not_expire(tmp_path: Path) -> None:
    jobs = _jobs(tmp_path, FakeExporter())
    done = _wait(jobs, jobs.submit(_plan(tmp_path), retention_days=0).id)
    assert done.expires_at is None


def test_the_password_reaches_the_export_but_never_the_job_record(tmp_path: Path) -> None:
    exporter = FakeExporter()
    jobs = _jobs(tmp_path, exporter)
    done = _wait(jobs, jobs.submit(_plan(tmp_path, sensitive=True), password=PASSWORD).id)

    assert exporter.passwords == [PASSWORD]
    assert done.selection["sensitive"] is True
    for path in (tmp_path / "backups" / "jobs").iterdir():
        assert PASSWORD not in path.read_text()


def test_a_second_job_is_refused_while_one_is_active(tmp_path: Path) -> None:
    exporter = FakeExporter(block=True)
    jobs = _jobs(tmp_path, exporter)
    first = jobs.submit(_plan(tmp_path))
    exporter.started.wait(2)

    with pytest.raises(BackupInProgressError, match=first.id):
        jobs.submit(_plan(tmp_path))

    exporter.release.set()
    _wait(jobs, first.id)
    second = jobs.submit(_plan(tmp_path))  # free again once the first one ended
    assert _wait(jobs, second.id).state == "done"


def test_cancel_stops_the_job_and_leaves_it_cancelled(tmp_path: Path) -> None:
    exporter = FakeExporter(block=True)
    jobs = _jobs(tmp_path, exporter)
    job = jobs.submit(_plan(tmp_path))
    exporter.started.wait(2)

    assert jobs.cancel(job.id).id == job.id
    done = _wait(jobs, job.id)

    assert done.state == "cancelled"
    assert done.path is None
    assert jobs.file_of(job.id) is None
    with pytest.raises(BackupError, match="ya terminó"):
        jobs.cancel(job.id)
    with pytest.raises(BackupError, match="No existe"):
        jobs.cancel("bk-000000000000")


class _ProbedLock:
    """A lock that calls ``probe`` after every release: what another thread could see."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.probe: Callable[[], None] | None = None

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *_: object) -> None:
        self._lock.release()
        probe, self.probe = self.probe, None  # the probe itself takes the lock
        if probe is not None:
            probe()
            self.probe = probe


def test_a_job_seen_as_finished_no_longer_holds_the_slot(tmp_path: Path) -> None:
    exporter = FakeExporter(block=True)
    jobs = _jobs(tmp_path, exporter)
    lock = _ProbedLock()
    jobs._lock = lock  # type: ignore[assignment]
    job = jobs.submit(_plan(tmp_path))
    assert exporter.started.wait(2)
    outcomes: list[str] = []

    def probe() -> None:
        seen = jobs.get(job.id)
        if seen is None or seen.active:
            return
        try:
            jobs.cancel(job.id)
            outcomes.append("cancel accepted")
        except BackupError as exc:
            outcomes.append(str(exc))

    lock.probe = probe
    exporter.release.set()
    for thread in threading.enumerate():
        if thread.name == f"backup-{job.id}":
            thread.join(2)

    assert outcomes
    assert all("ya terminó" in outcome for outcome in outcomes), outcomes


@pytest.mark.parametrize(
    "error, message",
    [
        (BackupError("Agente inexistente: x."), "Agente inexistente: x."),
        (
            RuntimeError("contenido privado"),
            "Error inesperado durante la exportación (RuntimeError)",
        ),
    ],
)
def test_a_failed_export_is_recorded_without_raw_exception_text(
    tmp_path: Path, error: Exception, message: str
) -> None:
    jobs = _jobs(tmp_path, FakeExporter(error=error))
    done = _wait(jobs, jobs.submit(_plan(tmp_path)).id)
    assert done.state == "failed"
    assert done.error is not None and done.error.startswith(message)
    assert "contenido privado" not in done.error


def test_shutdown_cancels_and_marks_the_job_interrupted_after_it_stops(tmp_path: Path) -> None:
    exporter = FakeExporter(block=True)
    jobs = _jobs(tmp_path, exporter)
    job = jobs.submit(_plan(tmp_path))
    exporter.started.wait(2)

    jobs.shutdown(timeout=5)

    stored = JobStore(tmp_path / "backups" / "jobs").get(job.id)
    assert stored is not None and stored.state == "interrupted"
    with pytest.raises(BackupError, match="deteniendo"):
        jobs.submit(_plan(tmp_path))


def test_a_worker_that_does_not_stop_in_time_is_written_interrupted_and_stays_so(
    tmp_path: Path,
) -> None:
    exporter = FakeExporter(block=True)
    exporter.ignore_cancel = True  # stuck in a VACUUM INTO
    jobs = _jobs(tmp_path, exporter)
    job = jobs.submit(_plan(tmp_path))
    exporter.started.wait(2)

    jobs.shutdown(timeout=0.05)
    exporter.release.set()  # it finishes after the process "exited"
    threading.Event().wait(0.2)

    stored = JobStore(tmp_path / "backups" / "jobs").get(job.id)
    assert stored is not None and stored.state == "interrupted"


def test_start_sweeps_jobs_a_killed_process_left_active(tmp_path: Path) -> None:
    store = JobStore(tmp_path.resolve() / "backups" / "jobs")
    for job_id, state in (("bk-aaaaaaaaaaaa", "running"), ("bk-bbbbbbbbbbbb", "done")):
        store.save(BackupJob(job_id, state, NOW.isoformat(), {}))  # type: ignore[arg-type]

    swept = _jobs(tmp_path, FakeExporter()).start()

    assert [job.id for job in swept] == ["bk-aaaaaaaaaaaa"]
    assert store.get("bk-aaaaaaaaaaaa").state == "interrupted"  # type: ignore[union-attr]
    assert store.get("bk-bbbbbbbbbbbb").state == "done"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "bad", ["../../etc/passwd", "bk-AAAAAAAAAAAA", "bk-1", "", "bk-aaaaaaaaaaaa/x"]
)
def test_malformed_ids_never_become_paths(tmp_path: Path, bad: str) -> None:
    jobs = _jobs(tmp_path, FakeExporter())
    assert jobs.get(bad) is None
    assert jobs.file_of(bad) is None


def test_file_of_serves_only_the_recorded_backup_inside_the_output_folder(tmp_path: Path) -> None:
    out = tmp_path.resolve() / "backups"
    store = JobStore(out / "jobs")
    outside = tmp_path / "elsewhere.zip"
    outside.write_bytes(b"x")
    out.mkdir(exist_ok=True)
    link = out / "inaki-backup-pi-link.zip"
    os.symlink(outside, link)
    cases = {
        "bk-000000000001": str(outside),  # outside the folder
        "bk-000000000002": str(link),  # a symlink
        "bk-000000000003": str(out / "inaki-backup-pi-gone.zip"),  # expired / deleted
        "bk-000000000004": str(out / "jobs" / "bk-000000000004.json"),  # not a backup name
    }
    for job_id, path in cases.items():
        store.save(BackupJob(job_id, "done", NOW.isoformat(), {}, path=path))
    jobs = _jobs(tmp_path, FakeExporter())
    assert all(jobs.file_of(job_id) is None for job_id in cases)


def test_retention_runs_before_the_next_export(tmp_path: Path) -> None:
    out = tmp_path.resolve() / "backups"
    out.mkdir()
    old = out / "inaki-backup-pi-20261201-000000.zip"
    old.write_bytes(b"old")
    stamp = (NOW - timedelta(days=8)).timestamp()
    os.utime(old, (stamp, stamp))
    store = JobStore(out / "jobs")
    store.save(BackupJob("bk-000000000009", "done", (NOW - timedelta(days=8)).isoformat(), {}))

    jobs = _jobs(tmp_path, FakeExporter())
    _wait(jobs, jobs.submit(_plan(tmp_path), retention_days=7).id)

    assert not old.exists()
    assert store.get("bk-000000000009") is None
    assert len(jobs.all_jobs()) == 1


def test_an_expired_backup_is_no_longer_served_even_before_retention_deletes_it(
    tmp_path: Path,
) -> None:
    now = [NOW]
    jobs = _jobs(tmp_path, FakeExporter(), clock=lambda: now[0])
    done = _wait(jobs, jobs.submit(_plan(tmp_path), retention_days=7).id)
    assert jobs.file_of(done.id) is not None

    now[0] = NOW + timedelta(days=7)
    assert jobs.file_of(done.id) is None
    assert Path(str(done.path)).exists()  # still on disk until the next export


def test_a_symlinked_backups_folder_still_serves_and_purges(tmp_path: Path) -> None:
    drive = tmp_path / "usb"
    drive.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    os.symlink(drive, home / "backups")
    old = drive / "inaki-backup-pi-20261201-000000.zip"
    old.write_bytes(b"old")
    stamp = (NOW - timedelta(days=8)).timestamp()
    os.utime(old, (stamp, stamp))
    jobs = _jobs(home, FakeExporter())

    done = _wait(jobs, jobs.submit(_plan(home), retention_days=7).id)

    assert jobs.file_of(done.id) == drive.resolve() / "inaki-backup-pi-20261219-120000.zip"
    assert not old.exists()


def test_start_survives_a_jobs_folder_it_cannot_write(tmp_path: Path) -> None:
    folder = tmp_path.resolve() / "backups" / "jobs"
    JobStore(folder).save(BackupJob("bk-aaaaaaaaaaaa", "running", NOW.isoformat(), {}))
    folder.chmod(0o500)
    try:
        swept = _jobs(tmp_path, FakeExporter()).start()
    finally:
        folder.chmod(0o700)
    assert [job.id for job in swept] == ["bk-aaaaaaaaaaaa"]  # reported, the daemon starts


def test_shutdown_never_overwrites_a_job_that_already_finished(tmp_path: Path) -> None:
    from inaki.backup.jobs import _Active

    jobs = _jobs(tmp_path, FakeExporter())
    job = BackupJob("bk-cccccccccccc", "done", NOW.isoformat(), {}, path="x")
    JobStore(tmp_path.resolve() / "backups" / "jobs").save(job)
    release = threading.Event()
    alive = threading.Thread(target=release.wait, daemon=True)  # done, still logging
    alive.start()
    jobs._active = _Active(job, threading.Event(), alive)
    try:
        jobs.shutdown(timeout=0.01)
    finally:
        release.set()
    stored = JobStore(tmp_path.resolve() / "backups" / "jobs").get(job.id)
    assert stored is not None and stored.state == "done"


def test_submit_is_refused_while_the_cli_holds_the_backup_lock(tmp_path: Path) -> None:
    from inaki.backup.lock import backup_lock

    jobs = _jobs(tmp_path, FakeExporter())
    with backup_lock(tmp_path.resolve()):
        with pytest.raises(BackupInProgressError, match="en curso"):
            jobs.submit(_plan(tmp_path))
    assert jobs.all_jobs() == []
