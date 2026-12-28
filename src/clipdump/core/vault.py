"""The vault: a SQLite ledger and cache that sits next to a compressed library.

The vault *remembers* (probe results, "output was larger" outcomes, storage snapshots) so
later runs can skip work, and it *logs* what happened. It never decides what counts as
verified: that is read from the disk every time (a final file with the source's modified time
and length, see `batch.py`). Deleting the vault only
costs time (re-probing, retrying files that came out larger), never correctness.

Files are identified by a fingerprint of (path, size, mtime). If any of those change, the
vault treats it as a new file and everything is recomputed.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

from clipdump.core.paths import VAULT_DIRNAME, path_key
from clipdump.core.presets import Encoder, Preset, video_args
from clipdump.core.scan import VideoFile

VAULT_FILENAME = "vault.db"

# Outcome status text. Matches `batch.Status.LARGER`; kept as a plain string so the vault
# does not import batch (batch imports the vault).
LARGER = "larger"

Clock = Callable[[], datetime]


class VaultError(Exception):
    """The vault could not be opened or used (corrupt, newer schema, read-only misuse)."""


def default_vault_path(out_dir: Path | str) -> Path:
    """Where `compress --out <dir>` keeps its vault unless `--vault` says otherwise."""
    return Path(out_dir) / VAULT_DIRNAME / VAULT_FILENAME


# --- Fingerprints ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """One exact version of one file. A moved, edited or touched file gets a new fingerprint."""

    path_key: str
    size_bytes: int
    mtime_ns: int


def fingerprint(video: VideoFile) -> Fingerprint:
    return Fingerprint(path_key(video.path), video.size_bytes, video.mtime_ns)


def settings_key(preset: Preset, encoder: Encoder, audio: str) -> str:
    """A short hash of the *effective* encode settings: the real ffmpeg video args plus the
    audio mode. Tuning a preset's numbers changes the key even if its name stays the same,
    so a remembered "output was larger" is retried after calibration."""
    payload = json.dumps([video_args(preset, encoder), audio])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# --- Records --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    """One file's result in one run, as written to the ledger."""

    fingerprint: Fingerprint
    game: str
    relative: str
    status: str
    preset: str
    encoder: str
    settings_key: str
    detail: str = ""
    output_path: str | None = None
    output_bytes: int | None = None
    ssim_scores: tuple[float, ...] = ()
    elapsed: float = 0.0
    source_path: Path | None = None  # the clip
    game_folder: Path | None = None


@dataclass(frozen=True, slots=True)
class CompressedOutput:
    """A ledger entry for a file that was compressed and committed: candidates for replace."""

    fingerprint: Fingerprint  # the source as it was when compressed
    source: Path  # the clip that was compressed
    output_path: str  # where its copy was written; a layout move may have moved it since
    output_bytes: int | None


@dataclass(frozen=True, slots=True)
class LastOutcome:
    """The newest compress outcome (compressed, larger or failed) logged for a path."""

    fingerprint: Fingerprint  # the file version it was recorded for
    status: str
    detail: str
    preset: str
    encoder: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class LargerRecord:
    """A remembered "output was not smaller than the source" for one file version."""

    recorded_at: datetime
    preset: str
    encoder: str
    output_bytes: int | None


@dataclass(frozen=True, slots=True)
class GameSnapshot:
    """Storage for one game at the end of one run."""

    game: str
    files: int
    source_bytes: int
    compressed_files: int  # files that have a verified output (new this run or resumed)
    compressed_source_bytes: int  # source size of those files
    output_bytes: int  # size of their outputs
    skipped: int
    larger: int
    failed: int
    # Clips whose original was replaced by its compressed copy (and is held or deleted).
    replaced_files: int = 0
    replaced_source_bytes: int = 0  # size of those originals
    replaced_bytes: int = 0  # size of the copies in their place (part of `source_bytes`)
    folder: str = ""  # the game folder; empty in snapshots made by clipdump 0.4 or older

    @property
    def saved_bytes(self) -> int:
        """Originals minus their compressed copies, whether or not they are replaced yet."""
        return (
            self.compressed_source_bytes
            - self.output_bytes
            + self.replaced_source_bytes
            - self.replaced_bytes
        )


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What one run saw: the games it looked at completely, which need not be all of them."""

    run_id: int
    taken_at: datetime
    source_root: str  # the library root of a run by clipdump 0.4 or older, else empty
    games: tuple[GameSnapshot, ...]


@dataclass(frozen=True, slots=True)
class RunRecord:
    """One compress run, for the history."""

    run_id: int
    started_at: datetime
    preset: str
    encoder: str
    finished: bool  # False: it was killed, or is still running
    interrupted: bool
    games: tuple[tuple[str, str], ...]  # (name, game folder or "") of the clips it worked on
    compressed: int
    failed: int
    saved_bytes: int
    elapsed: float  # seconds spent encoding and checking


# --- Schema ---------------------------------------------------------------------------------

# MIGRATIONS[i] upgrades a vault from schema version i to i + 1. Never edit a released entry;
# append a new one instead. The version lives in SQLite's built-in `PRAGMA user_version`.
_V1 = """
CREATE TABLE probes (
    path_key     TEXT PRIMARY KEY,
    size_bytes   INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    ffprobe_json TEXT NOT NULL,
    probed_at    TEXT NOT NULL
);
CREATE TABLE runs (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    source_root TEXT NOT NULL,
    out_dir     TEXT NOT NULL,
    preset      TEXT NOT NULL,
    encoder     TEXT NOT NULL,
    audio       TEXT NOT NULL,
    interrupted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE outcomes (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    path_key     TEXT NOT NULL,
    size_bytes   INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    game         TEXT NOT NULL,
    relative     TEXT NOT NULL,
    status       TEXT NOT NULL,
    preset       TEXT NOT NULL,
    encoder      TEXT NOT NULL,
    settings_key TEXT NOT NULL,
    output_path  TEXT,
    output_bytes INTEGER,
    ssim_worst   REAL,
    ssim_scores  TEXT,
    detail       TEXT NOT NULL,
    elapsed      REAL NOT NULL,
    recorded_at  TEXT NOT NULL
);
CREATE INDEX outcomes_by_fingerprint ON outcomes (path_key, size_bytes, mtime_ns);
CREATE TABLE snapshots (
    id                      INTEGER PRIMARY KEY,
    run_id                  INTEGER NOT NULL REFERENCES runs(id),
    taken_at                TEXT NOT NULL,
    source_root             TEXT NOT NULL,
    game                    TEXT NOT NULL,
    files                   INTEGER NOT NULL,
    source_bytes            INTEGER NOT NULL,
    compressed_files        INTEGER NOT NULL,
    compressed_source_bytes INTEGER NOT NULL,
    output_bytes            INTEGER NOT NULL,
    skipped                 INTEGER NOT NULL,
    larger                  INTEGER NOT NULL,
    failed                  INTEGER NOT NULL
);
CREATE INDEX snapshots_by_run ON snapshots (run_id);
"""

# 0.5: output paths follow the game folder, not a library root. Clips and games are recorded by
# their full path; rows written before have NULL there and are read through `source_root`.
_V2 = """
ALTER TABLE outcomes  ADD COLUMN source_path TEXT;
ALTER TABLE outcomes  ADD COLUMN game_folder TEXT;
ALTER TABLE snapshots ADD COLUMN game_folder TEXT;
ALTER TABLE snapshots ADD COLUMN replaced_files INTEGER NOT NULL DEFAULT 0;
ALTER TABLE snapshots ADD COLUMN replaced_source_bytes INTEGER NOT NULL DEFAULT 0;
ALTER TABLE snapshots ADD COLUMN replaced_bytes INTEGER NOT NULL DEFAULT 0;
"""

MIGRATIONS: tuple[str, ...] = (_V1, _V2)
SCHEMA_VERSION = len(MIGRATIONS)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _connect(target: str, *, uri: bool) -> sqlite3.Connection:
    # isolation_level=None: we issue BEGIN/COMMIT ourselves. Python's default mode opens
    # transactions implicitly and `executescript` would commit mid-migration.
    # timeout=5: a second clipdump process waits for the lock instead of failing at once.
    conn = sqlite3.connect(target, uri=uri, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _migrate(conn: sqlite3.Connection) -> None:
    version = _user_version(conn)
    if version > SCHEMA_VERSION:
        raise VaultError(
            f"vault schema version {version} was created by a newer clipdump "
            f"(this one understands up to {SCHEMA_VERSION})"
        )
    for target in range(version + 1, SCHEMA_VERSION + 1):
        # One transaction per step: a crash mid-migration leaves the previous version intact.
        script = MIGRATIONS[target - 1]
        try:
            conn.executescript(
                f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {target};\nCOMMIT;"
            )
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


class Vault:
    """An open vault. Use `Vault.open` (read-write, creates) or `Vault.open_readonly`."""

    def __init__(
        self, conn: sqlite3.Connection, path: Path, *, readonly: bool, clock: Clock
    ) -> None:
        self._conn = conn
        self.path = path
        self.readonly = readonly
        self._clock = clock

    # --- Opening and closing ---

    @classmethod
    def open(cls, path: Path | str, *, clock: Clock = _utc_now) -> Self:
        """Open the vault at `path` for writing, creating it (and its folder) if needed."""
        path = Path(path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = _connect(str(path), uri=False)
        except (OSError, sqlite3.Error) as exc:
            raise VaultError(f"{path}: could not open the vault ({exc})") from exc
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            _migrate(conn)
        except sqlite3.Error as exc:  # e.g. "file is not a database"
            conn.close()
            raise VaultError(f"{path}: not a usable vault ({exc})") from exc
        except BaseException:
            conn.close()
            raise
        return cls(conn, path, readonly=False, clock=clock)

    @classmethod
    def open_readonly(cls, path: Path | str, *, clock: Clock = _utc_now) -> Self | None:
        """Open an existing vault without writing anything. Returns None if there is none.

        Used by dry runs and `stats`, which must never create files.
        """
        path = Path(path)
        if not path.is_file():
            return None
        # `mode=ro` through a file: URI. `as_uri` percent-escapes spaces, `#`, `?` and so on.
        try:
            conn = _connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            version = _user_version(conn)
        except sqlite3.Error as exc:
            raise VaultError(f"{path}: not a usable vault ({exc})") from exc
        if version != SCHEMA_VERSION:
            conn.close()
            newer = version > SCHEMA_VERSION
            why = "was created by a newer clipdump" if newer else "needs upgrading by `compress`"
            raise VaultError(f"{path}: vault schema version {version} {why}")
        return cls(conn, path, readonly=True, clock=clock)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def schema_version(self) -> int:
        return _user_version(self._conn)

    # --- Helpers ---

    def _now(self) -> str:
        return self._clock().astimezone(UTC).isoformat(timespec="seconds")

    def _require_writable(self) -> None:
        if self.readonly:
            raise VaultError("the vault was opened read-only")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Group several writes so they land together or not at all (even on Ctrl+C)."""
        self._require_writable()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.execute("COMMIT")

    # --- Probe cache ---

    def cached_probe(self, fp: Fingerprint) -> dict[str, Any] | None:
        """ffprobe's raw JSON for exactly this file version, or None on a miss."""
        row = self._conn.execute(
            "SELECT ffprobe_json FROM probes"
            " WHERE path_key = ? AND size_bytes = ? AND mtime_ns = ?",
            (fp.path_key, fp.size_bytes, fp.mtime_ns),
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["ffprobe_json"])
        except json.JSONDecodeError:
            return None  # a damaged cache entry is just a miss
        return cast(dict[str, Any], data) if isinstance(data, dict) else None

    def store_probe(self, fp: Fingerprint, data: dict[str, Any]) -> None:
        """Remember a probe. Replaces whatever was stored for this path before."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO probes"
                " (path_key, size_bytes, mtime_ns, ffprobe_json, probed_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (fp.path_key, fp.size_bytes, fp.mtime_ns, json.dumps(data), self._now()),
            )

    # --- Runs and outcomes ---

    def start_run(
        self, *, out_dir: Path | str, preset: str, encoder: str, audio: str, source_root: str = ""
    ) -> int:
        """Log the start of a real compress run and return its id. `source_root` only exists
        for runs of clipdump 0.4 and older."""
        with self._transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO runs (started_at, source_root, out_dir, preset, encoder, audio)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self._now(),
                    source_root,
                    _absolute_text(out_dir),
                    preset,
                    encoder,
                    audio,
                ),
            )
        return int(cursor.lastrowid or 0)

    def finish_run(self, run_id: int, *, interrupted: bool) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE runs SET finished_at = ?, interrupted = ? WHERE id = ?",
                (self._now(), int(interrupted), run_id),
            )

    def record_outcome(self, run_id: int, outcome: Outcome) -> None:
        """Append one file's result to the ledger (its own transaction)."""
        fp = outcome.fingerprint
        scores = outcome.ssim_scores
        output = None if outcome.output_path is None else _absolute_text(outcome.output_path)
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO outcomes (run_id, path_key, size_bytes, mtime_ns, game, relative,"
                " status, preset, encoder, settings_key, output_path, output_bytes, ssim_worst,"
                " ssim_scores, detail, elapsed, recorded_at, source_path, game_folder)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id, fp.path_key, fp.size_bytes, fp.mtime_ns, outcome.game,
                    outcome.relative, outcome.status, outcome.preset, outcome.encoder,
                    outcome.settings_key, output, outcome.output_bytes,
                    min(scores) if scores else None, json.dumps(list(scores)) if scores else None,
                    outcome.detail, outcome.elapsed, self._now(),
                    _optional_text(outcome.source_path), _optional_text(outcome.game_folder),
                ),
            )  # fmt: skip

    def larger_before(self, fp: Fingerprint, settings_key: str) -> LargerRecord | None:
        """If the latest outcome for this exact file version *and* these exact settings was
        "output was not smaller", return it. A later success or failure cancels the memory."""
        row = self._conn.execute(
            "SELECT status, recorded_at, preset, encoder, output_bytes FROM outcomes"
            " WHERE path_key = ? AND size_bytes = ? AND mtime_ns = ? AND settings_key = ?"
            " ORDER BY id DESC LIMIT 1",
            (fp.path_key, fp.size_bytes, fp.mtime_ns, settings_key),
        ).fetchone()
        if row is None or row["status"] != LARGER:
            return None
        return LargerRecord(
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
            preset=row["preset"],
            encoder=row["encoder"],
            output_bytes=row["output_bytes"],
        )

    def latest_outcomes(self) -> dict[str, LastOutcome]:
        """The newest compress outcome per path key, whatever the settings. Read-only; for
        showing history. Quarantine log entries (replaced/restored/purged) are left out."""
        rows = self._conn.execute(
            "SELECT o.path_key, o.size_bytes, o.mtime_ns, o.status, o.detail, o.preset,"
            " o.encoder, o.recorded_at FROM outcomes o JOIN ("
            "  SELECT path_key, MAX(id) AS id FROM outcomes"
            "  WHERE status IN ('compressed', 'larger', 'failed') GROUP BY path_key"
            ") newest ON newest.id = o.id"
        ).fetchall()
        return {
            r["path_key"]: LastOutcome(
                fingerprint=Fingerprint(r["path_key"], r["size_bytes"], r["mtime_ns"]),
                status=r["status"],
                detail=r["detail"],
                preset=r["preset"],
                encoder=r["encoder"],
                recorded_at=datetime.fromisoformat(r["recorded_at"]),
            )
            for r in rows
        }

    def compressed_outputs(self) -> list[CompressedOutput]:
        """Every "compressed" outcome that recorded an output path, newest first."""
        rows = self._conn.execute(
            "SELECT o.path_key, o.size_bytes, o.mtime_ns, o.relative, o.output_path,"
            " o.output_bytes, o.source_path, r.source_root"
            " FROM outcomes o JOIN runs r ON r.id = o.run_id"
            " WHERE o.status = 'compressed' AND o.output_path IS NOT NULL ORDER BY o.id DESC"
        ).fetchall()
        return [
            CompressedOutput(
                Fingerprint(r["path_key"], r["size_bytes"], r["mtime_ns"]),
                Path(r["source_path"] or Path(r["source_root"]) / r["relative"]),
                r["output_path"],
                r["output_bytes"],
            )
            for r in rows
        ]

    def compress_runs(self) -> list[RunRecord]:
        """Every compress run, newest first. Replace, restore and purge are logged as runs too
        (see quarantine.log_to_vault) and left out here."""
        outcomes: dict[int, list[sqlite3.Row]] = {}
        for row in self._conn.execute(
            "SELECT run_id, game, game_folder, size_bytes, output_bytes, status, elapsed"
            " FROM outcomes ORDER BY id"
        ):
            outcomes.setdefault(row["run_id"], []).append(row)
        runs = self._conn.execute(
            "SELECT * FROM runs WHERE preset NOT IN ('replace', 'restore', 'purge', 'undo')"
            " ORDER BY id DESC"
        ).fetchall()
        records: list[RunRecord] = []
        for run in runs:
            rows = outcomes.get(run["id"], [])
            done = [r for r in rows if r["status"] == "compressed"]
            records.append(
                RunRecord(
                    run_id=run["id"],
                    started_at=datetime.fromisoformat(run["started_at"]),
                    preset=run["preset"],
                    encoder=run["encoder"],
                    finished=run["finished_at"] is not None,
                    interrupted=bool(run["interrupted"]),
                    games=tuple(dict.fromkeys((r["game"], r["game_folder"] or "") for r in rows)),
                    compressed=len(done),
                    failed=sum(1 for r in rows if r["status"] == "failed"),
                    saved_bytes=sum(r["size_bytes"] - (r["output_bytes"] or 0) for r in done),
                    elapsed=sum(r["elapsed"] for r in rows),
                )
            )
        return records

    # --- Snapshots ---

    def add_snapshot(
        self, run_id: int, games: Iterable[GameSnapshot], *, source_root: str = ""
    ) -> None:
        """Store one row per game, all with the same timestamp, in one transaction. Only games
        the run saw completely: a part of a game would look like the whole of it."""
        taken_at = self._now()
        with self._transaction() as conn:
            conn.executemany(
                "INSERT INTO snapshots (run_id, taken_at, source_root, game, files,"
                " source_bytes, compressed_files, compressed_source_bytes, output_bytes,"
                " skipped, larger, failed, replaced_files, replaced_source_bytes,"
                " replaced_bytes, game_folder)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        run_id, taken_at, source_root, g.game, g.files, g.source_bytes,
                        g.compressed_files, g.compressed_source_bytes, g.output_bytes,
                        g.skipped, g.larger, g.failed, g.replaced_files,
                        g.replaced_source_bytes, g.replaced_bytes, g.folder or None,
                    )
                    for g in games
                ],
            )  # fmt: skip

    def snapshots(self) -> list[Snapshot]:
        """Every snapshot, newest first."""
        grouped: dict[int, list[sqlite3.Row]] = {}
        for row in self._conn.execute("SELECT * FROM snapshots ORDER BY id"):
            grouped.setdefault(row["run_id"], []).append(row)
        return [
            Snapshot(
                run_id=run_id,
                taken_at=datetime.fromisoformat(rows[0]["taken_at"]),
                source_root=rows[0]["source_root"],
                games=tuple(_game_snapshot(r) for r in rows),
            )
            for run_id, rows in sorted(grouped.items(), reverse=True)
        ]


def _absolute_text(path: Path | str) -> str:
    """Every path is stored absolute (it is read back from other working folders), but not
    case-folded, so it displays nicely."""
    return str(Path(path).resolve())


def _optional_text(path: Path | None) -> str | None:
    return None if path is None else _absolute_text(path)


def _game_snapshot(row: sqlite3.Row) -> GameSnapshot:
    return GameSnapshot(
        game=row["game"],
        files=row["files"],
        source_bytes=row["source_bytes"],
        compressed_files=row["compressed_files"],
        compressed_source_bytes=row["compressed_source_bytes"],
        output_bytes=row["output_bytes"],
        skipped=row["skipped"],
        larger=row["larger"],
        failed=row["failed"],
        replaced_files=row["replaced_files"],
        replaced_source_bytes=row["replaced_source_bytes"],
        replaced_bytes=row["replaced_bytes"],
        folder=row["game_folder"] or "",
    )
