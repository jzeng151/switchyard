"""Windows host lease and restart state, confined to the trusted lab root."""

import msvcrt
import re
import sqlite3
from contextlib import closing, contextmanager
from time import monotonic, sleep


class StorageBusy(RuntimeError):
    """SQLite refused a statement because of a temporary lock."""


class RetryTransition(StorageBusy):
    """Yield the writer before reselecting a scheduler-owned transition."""


def _locked(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:  # Python 3.10 does not expose SQLite result codes.
        return str(exc) in ("database is locked", "database table is locked")
    return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


@contextmanager
def opening_store():
    """Translate storage setup errors only, not runtime or shutdown failures."""
    try:
        yield
    except OSError as exc:
        raise RuntimeError(
            "Cannot open the recovery folder. Check for a file blocking a "
            "directory, close other users of the files, check write access "
            "and retry the same queue without deleting its history."
        ) from exc
    except sqlite3.Error as exc:
        raise RuntimeError(
            "Cannot open recovery storage with WAL and FULL sync. "
            "Close other database users, check local folder write access "
            "and retry the same queue without deleting its files."
        ) from exc


@contextmanager
def exclusive_store(base, name):
    if type(name) is not str or not re.fullmatch(r"[a-z0-9_-]{1,48}", name):
        raise ValueError("Use 1-48 lowercase letters, digits, _ or - for recovery")
    root = base.resolve() / f"queue-state-{name}"
    root.mkdir(parents=True, exist_ok=True)
    for path in (root, root / "host.lock", root / "jobs.db", root / "work"):
        if path.resolve() != path:
            raise RuntimeError(
                "Redirected recovery workspace or store. Restore the original "
                "local folder and retry the same queue."
            )
    # Windows drops this byte-range lock on process death. Never unlink the
    # lock file: contenders must open the same file throughout a handover.
    with (root / "host.lock").open("a+b") as lease:
        lease.seek(0)
        try:
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                "Recovery queue already open or lock unavailable. Wait for the "
                "other host to close, check folder access and retry the same queue."
            ) from exc
        # A crashed writer may have committed history only in the WAL. Never
        # discard a sidecar or open it through a redirected path.
        database = root / "jobs.db"
        for filename in ("jobs.db-wal", "jobs.db-shm", "jobs.db-journal"):
            path = root / filename
            if path.resolve() != path or (
                path.exists()
                and (
                    not path.is_file()
                    or not database.is_file()
                    # SQLite can discard a WAL when initializing an empty
                    # placeholder. A WAL database has at least one 512+ byte page.
                    or (filename == "jobs.db-wal" and database.stat().st_size < 512)
                )
            ):
                raise RuntimeError(
                    "Unsafe or incomplete WAL store. Check the original local "
                    "queue folder and retry without deleting its files."
                )
        with closing(
            sqlite3.connect(database, check_same_thread=False, isolation_level=None)
        ) as db:
            yield Journal(db, root)


class Workspaces:
    """Only the fixed fixtures' work directories, never paths from the DB."""

    def __init__(self, journal):
        self.journal = journal
        self.name = journal.root / "work"
        self.name.mkdir(exist_ok=True)
        self.cleanup()

    def cleanup(self):
        # Both fixture generations keep their initial Windows cwd. A previous
        # host's kill-on-close can still be draining when its lease is freed.
        # Do not admit work while an old workspace is locked or unexpected.
        deadline = monotonic() + 5
        owned = {
            str(r[0] - 1)
            for r in self.journal.db.execute(
                "SELECT seq FROM jobs WHERE state IN ('claimed', 'interrupted') OR started IS NOT NULL"
            )
        }
        if self.name.resolve() != self.name:
            raise RuntimeError(
                "Redirected recovery workspace. Restore the original folder and retry."
            )
        for path in self.name.iterdir():
            if path.name not in owned or path.resolve() != path or not path.is_dir():
                raise RuntimeError(
                    "Unexpected recovery workspace. Verify the original folder contents and retry without deleting history."
                )
            while True:
                try:
                    for marker in ("release", "ready", "pid"):
                        (path / marker).unlink(missing_ok=True)
                    path.rmdir()
                    break
                except PermissionError:
                    if monotonic() >= deadline:
                        raise
                    sleep(0.025)


class Journal:
    """One host. Each transition is one committed SQLite statement."""

    def __init__(self, db, root):
        self.db = db
        self.root = root.resolve()
        self._stop_at = None
        # WAL persists in the file; synchronization is per connection. Check
        # actual settings before schema writes or recovery can consume a job.
        db.execute("PRAGMA synchronous=FULL")
        mode = db.execute("PRAGMA journal_mode=WAL").fetchone()
        sync = db.execute("PRAGMA synchronous").fetchone()
        if mode != ("wal",) or sync != (2,):
            raise sqlite3.NotSupportedError("SQLite did not confirm WAL and FULL sync")
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE IF NOT EXISTS owners (id TEXT PRIMARY KEY)")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            seq INTEGER PRIMARY KEY, ticket TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL REFERENCES owners(id), project TEXT NOT NULL,
            fixture TEXT NOT NULL, timeout REAL NOT NULL, submitted REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', exit_code INTEGER,
            started REAL, finished REAL)""")
        # Pre-ID tickets keep NULL. Never infer a request from matching inputs.
        if not any(
            r["name"] == "request_id" for r in db.execute("PRAGMA table_info(jobs)")
        ):
            db.execute("ALTER TABLE jobs ADD COLUMN request_id TEXT")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS job_request ON jobs(owner, request_id)"
        )

    def owners(self):
        with opening_store():
            return {r[0]: {} for r in self.db.execute("SELECT id FROM owners")}

    def records(self):
        # There is no trustworthy exit code for an outstanding launch intent.
        with opening_store():
            self.db.execute(
                "UPDATE jobs SET state='interrupted', finished=? WHERE state='claimed'",
                (monotonic(),),
            )
            yield from self.db.execute("SELECT * FROM jobs ORDER BY seq")
            # Startup keeps SQLite's normal wait. For runtime writes use one
            # clock: SQLite must not wait again inside the final attempt.
            self.db.execute("PRAGMA busy_timeout=0")

    def begin_shutdown(self):
        # Signal only: the caller must not wait for the writer or use its DB.
        if self._stop_at is None:
            self._stop_at = monotonic() + 2

    def workspaces(self):
        with opening_store():
            return Workspaces(self)

    def claim(self, job):
        self._save(
            "UPDATE jobs SET state='claimed' WHERE ticket=? AND state='queued'",
            job.ticket,
            scheduler=True,
        )

    def cancel_pending(self, count, finished):
        self._save(
            "UPDATE jobs SET state='cancelled', finished=? WHERE state='queued'",
            finished,
            expected=count,
        )

    def _save(self, sql, *values, expected=1, scheduler=False):
        # Five seconds is a hard lock-wait budget for a client write but
        # only a turn with the writer for a scheduler claim or drained result.
        deadline = monotonic() + 5
        while True:
            try:
                if self.db.execute(sql, values).rowcount != expected:
                    raise RuntimeError("Inconsistent recovery record")
                return
            except sqlite3.Error as exc:
                if not _locked(exc) or self.db.in_transaction:
                    raise RuntimeError(
                        "Cannot save queue state; check recovery storage"
                    ) from exc
                sleep(0.025)
                now = monotonic()
                stop_at = self._stop_at
                if stop_at is not None and now >= stop_at:
                    raise StorageBusy(
                        "Recovery storage is locked during shutdown"
                    ) from exc
                if now >= deadline:
                    if scheduler:
                        if stop_at is None:
                            raise RetryTransition(
                                "Yielding the recovery writer"
                            ) from exc
                        continue  # Use the rest of the shared shutdown grace.
                    raise StorageBusy(
                        "Recovery storage is locked; retry after unlock"
                    ) from exc

    def register(self, owner):
        self._save("INSERT INTO owners VALUES (?)", owner)

    def accept(self, job):
        self._save(
            """INSERT INTO jobs(ticket, owner, project, fixture, timeout, submitted, request_id)
                      VALUES (?, ?, ?, ?, ?, ?, ?)""",
            job.ticket,
            job.submitter,
            job.project,
            job.fixture,
            job.timeout,
            job.submitted,
            job.request_id,
        )

    def accepted(self, job):
        if self.db.in_transaction:
            raise RuntimeError("Unconfirmed recovery transaction")
        return (
            self.db.execute(
                "SELECT 1 FROM jobs WHERE owner=? AND request_id=? AND ticket=? AND state='queued'",
                (job.submitter, job.request_id, job.ticket),
            ).fetchone()
            is not None
        )

    def finish(self, job, result):
        self._save(
            """UPDATE jobs SET state=?, exit_code=?, started=?, finished=?
                      WHERE ticket=? AND finished IS NULL""",
            result.state,
            result.exit_code,
            result.started,
            result.finished,
            job.ticket,
            scheduler=result.started is not None,
        )
