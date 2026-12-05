"""Local, worktree-scoped state with transactional revisions and writer fences."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from runtime.evidence import CandidateSnapshot, EvidenceCollection, EvidenceSession


SCHEMA_VERSION = 2
EXPORT_SCHEMA_VERSION = 1
APPLICATION_ID = 0x45435354
MAX_STATE_BYTES = 64 * 1024
MAX_CHECKPOINTS = 128
MAX_OBSERVATIONS = 256
BUSY_MS = 500
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TEXT_FIELDS = {
    "repo_identity", "branch", "head", "objective", "phase", "next_action",
    "candidate_hash", "spec_hash",
}
_OBJECT_FIELDS = {"authority", "requirements", "decision_locks", "work_units"}
_ARRAY_FIELDS = {"modified_paths", "evidence_refs", "findings", "stop_conditions"}
_SCHEMA_V1 = (
    """CREATE TABLE state (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        project_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE ownership (
        unit TEXT PRIMARY KEY, actor TEXT, fence INTEGER NOT NULL CHECK (fence > 0)
    )""",
    """CREATE TABLE checkpoints (
        revision INTEGER NOT NULL, label TEXT NOT NULL, payload TEXT NOT NULL,
        updated_at TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (revision, label)
    )""",
)
_OBSERVATION_SCHEMA = """CREATE TABLE observations (
    evidence_id TEXT PRIMARY KEY, state_revision INTEGER NOT NULL CHECK (state_revision > 0),
    candidate_sha256 TEXT NOT NULL, artifact_sha256 TEXT NOT NULL, exit_code INTEGER NOT NULL,
    actor_id TEXT NOT NULL, role TEXT NOT NULL, requirement_ids TEXT NOT NULL
)"""


class StateError(RuntimeError):
    """Structured state failure; messages avoid disclosing host paths or data."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Ownership:
    project_id: str
    unit: str
    actor: str
    fence: int


@dataclass(frozen=True)
class Snapshot:
    project_id: str
    revision: int
    payload: dict
    ownership: tuple[Ownership, ...]
    updated_at: str


@dataclass(frozen=True)
class StoredObservationClaim:
    evidence_id: str
    state_revision: int
    candidate_sha256: str
    artifact_sha256: str
    exit_code: int
    actor_id: str
    role: str
    requirement_ids: tuple[str, ...]

    @property
    def trust(self) -> str:
        return "STORED_CLAIM"


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _encode(payload: dict) -> str:
    if not isinstance(payload, dict) or payload.keys() - (_TEXT_FIELDS | _OBJECT_FIELDS | _ARRAY_FIELDS):
        raise StateError("INVALID", "unknown compact state fields")
    for fields, expected in ((_TEXT_FIELDS, str), (_OBJECT_FIELDS, dict), (_ARRAY_FIELDS, list)):
        if any(not isinstance(payload[key], expected) for key in payload.keys() & fields):
            raise StateError("INVALID", "invalid compact state field type")
    for name, unit in payload.get("work_units", {}).items():
        _identifier(name)
        if not isinstance(unit, dict):
            raise StateError("INVALID", "work-unit entries must be objects")
    try:
        _validate_json(payload)
        encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
        parts = []
        size = 0
        for part in encoder.iterencode(payload):
            size += len(part)
            if size > MAX_STATE_BYTES:
                raise StateError("INVALID", "compact state exceeds its size limit")
            parts.append(part)
    except (TypeError, ValueError, RecursionError) as exc:
        raise StateError("INVALID", "compact state must contain strict JSON values") from exc
    return "".join(parts)


def _validate_json(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("compact state nested too deeply")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > MAX_STATE_BYTES:
                raise ValueError("invalid JSON object key")
            _validate_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)
    elif isinstance(value, str):
        if len(value) > MAX_STATE_BYTES:
            raise ValueError("compact state string too large")
    elif value is not None and type(value) not in (bool, int, float):
        raise ValueError("invalid JSON value")


def _identifier(value: str) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 128 or not value.isascii()
            or any(not (character.isalnum() or character in "._-") for character in value)):
        raise StateError("INVALID", "invalid state identifier")
    return value


def _absolute_local(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise StateError("UNSAFE_PATH", "state paths must be absolute and scoped")
    if os.name == "nt":
        import ctypes

        if (len(path.drive) != 2 or path.drive[1] != ":" or any(":" in part for part in path.parts[1:])
                or ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) not in (2, 3, 6)):
            raise StateError("UNSAFE_PATH", "state paths must use a local Windows drive")
    return path


def _check_path(path: Path, *, directory: bool, create: bool = False) -> bool:
    """Check every ancestor for links and optionally create directories only."""
    component = Path(path.anchor)
    for index, part in enumerate(path.parts[1:], 1):
        component /= part
        try:
            info = component.lstat()
        except FileNotFoundError:
            if not (create and directory):
                return False
            component.mkdir(mode=0o700, exist_ok=True)
            info = component.lstat()
        expect_directory = index < len(path.parts) - 1 or directory
        expected = stat.S_ISDIR if expect_directory else stat.S_ISREG
        if not expected(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ) or (not expect_directory and info.st_nlink != 1):
            raise StateError("UNSAFE_PATH", "state paths must be regular files and directories without links")
    return True


def _outside_checkout(path: Path, roots: tuple[Path, ...]) -> Path:
    """Resolve the nearest existing directory and compare physical ancestors."""
    existing = path
    while not _check_path(existing, directory=True):
        existing = existing.parent
    canonical = existing.resolve(strict=True)
    root_stats = [root.stat() for root in roots]
    if any(os.path.samestat(parent.stat(), root_stat)
           for parent in (canonical, *canonical.parents) for root_stat in root_stats):
        raise StateError("UNSAFE_PATH", "state directory must be outside the checkout")
    return canonical / path.relative_to(existing)


def _directory_identity(path: Path) -> str:
    info = path.stat()
    if info.st_ino:
        return f"file:{info.st_dev}:{info.st_ino}"
    return "path:" + os.path.normcase(str(path))


def _db_error(exc: sqlite3.Error) -> StateError:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    message = str(exc).lower()
    if code in (5, 6) or "locked" in message:
        return StateError("BUSY", "state database is busy")
    if code in (11, 26) or "not a database" in message or "malformed" in message:
        return StateError("CORRUPT", "state database requires recovery")
    return StateError("STORAGE", "state database operation failed")


class StateStore:
    """One canonical SQLite database per trusted local project and worktree.

    The caller supplies a local state base outside its checkout. No secrets or
    transcripts belong in compact state. Host permissions protect the storage
    directory; database fences do not isolate worktree filesystem changes.
    """

    def __init__(self, base_dir: Path, project_root: Path, worktree_root: Path | None = None):
        project = _absolute_local(project_root)
        worktree = _absolute_local(worktree_root) if worktree_root is not None else project
        base = _absolute_local(base_dir)
        try:
            if not _check_path(project, directory=True) or not _check_path(worktree, directory=True):
                raise StateError("UNSAFE_PATH", "project and worktree must exist")
            self._roots = tuple(path.resolve(strict=True) for path in (project, worktree))
            base = _outside_checkout(base, self._roots)
            self.project_id = self._project_id()
        except OSError as exc:
            raise StateError("STORAGE", "local state storage is unavailable") from exc
        self.path = base / self.project_id / "state.db"

    def _project_id(self) -> str:
        identity = "\0".join(_directory_identity(path) for path in self._roots)
        return hashlib.sha256(os.fsencode(identity)).hexdigest()

    @contextmanager
    def _connection(self, *, write: bool = False, initialize: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            _absolute_local(self.path)
            for root in self._roots:
                if not _check_path(_absolute_local(root), directory=True):
                    raise StateError("FOREIGN", "project or worktree identity changed")
            if self._project_id() != self.project_id:
                raise StateError("FOREIGN", "project or worktree identity changed")
            if _outside_checkout(self.path.parent, self._roots) != self.path.parent:
                raise StateError("UNSAFE_PATH", "state directory identity changed")
            if initialize:
                _check_path(self.path.parent, directory=True, create=True)
            exists = _check_path(self.path, directory=False)
            if not exists and not initialize:
                raise StateError("MISSING", "state database has not been initialized")
            for suffix in ("-wal", "-shm", "-journal"):
                _check_path(self.path.with_name(self.path.name + suffix), directory=False)
            mode = "rwc" if initialize else ("rw" if write else "ro")
            conn = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=BUSY_MS / 1000,
                                   isolation_level=None)
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA trusted_schema = OFF")
                if not exists and os.name != "nt":
                    self.path.chmod(0o600)
                yield conn
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise _db_error(exc) from exc
        except OSError as exc:
            raise StateError("STORAGE", "local state storage is unavailable") from exc

    @staticmethod
    def _version(conn: sqlite3.Connection) -> tuple[int, int]:
        return conn.execute("PRAGMA user_version").fetchone()[0], conn.execute("PRAGMA application_id").fetchone()[0]

    @staticmethod
    def _require_v1_schema(conn: sqlite3.Connection) -> None:
        statements = {row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' LIMIT 4"
        )}
        if statements != set(_SCHEMA_V1):
            raise StateError("VERSION", "unrecognized version 1 state database")

    @contextmanager
    def _transaction(self, *, write: bool = False, initialize: bool = False) -> Iterator[sqlite3.Connection]:
        with self._connection(write=write, initialize=initialize) as conn:
            version, application = self._version(conn)
            if initialize and (version, application) == (0, 0):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").fetchone():
                    raise StateError("VERSION", "refusing to initialize an existing database with an unknown schema")
                conn.execute("PRAGMA journal_mode = WAL").fetchone()
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                version, application = self._version(conn)
                if initialize and (version, application) == (0, 0):
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").fetchone():
                        raise StateError("VERSION", "refusing to initialize an existing database with an unknown schema")
                    for statement in (*_SCHEMA_V1, _OBSERVATION_SCHEMA):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif (version, application) == (1, APPLICATION_ID):
                    self._require_v1_schema(conn)
                    if write:
                        self._snapshot(conn)
                        conn.execute(_OBSERVATION_SCHEMA)
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif (version, application) != (SCHEMA_VERSION, APPLICATION_ID):
                    raise StateError("VERSION", "unsupported state database schema")
                if write and conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                    raise StateError("STORAGE", "state database requires SQLite WAL support")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _decode(payload_text: object) -> dict:
        try:
            if not isinstance(payload_text, str) or len(payload_text) > MAX_STATE_BYTES:
                raise ValueError("invalid stored JSON length")
            payload = json.loads(payload_text, object_pairs_hook=_reject_duplicate_keys)
            _encode(payload)
        except (ValueError, StateError, RecursionError) as exc:
            raise StateError("CORRUPT", "compact state payload failed validation") from exc
        return payload

    def _snapshot(self, conn: sqlite3.Connection) -> Snapshot:
        row = conn.execute("SELECT project_id, revision, payload, updated_at FROM state WHERE singleton = 1").fetchone()
        if row is None:
            raise StateError("MISSING", "state database has no initialized record")
        if row[0] != self.project_id:
            raise StateError("FOREIGN", "state database belongs to another project or worktree")
        payload = self._decode(row[2])
        owners = tuple(Ownership(self.project_id, unit, actor, fence) for unit, actor, fence in conn.execute(
            "SELECT unit, actor, fence FROM ownership WHERE actor IS NOT NULL ORDER BY unit"
        ))
        return Snapshot(row[0], row[1], payload, owners, row[3])

    def initialize(self, payload: dict) -> Snapshot:
        encoded = _encode(payload)
        with self._transaction(write=True, initialize=True) as conn:
            existing = conn.execute("SELECT project_id FROM state WHERE singleton = 1").fetchone()
            if existing is not None:
                if existing[0] != self.project_id:
                    raise StateError("FOREIGN", "state database belongs to another project or worktree")
                raise StateError("CONFLICT", "state database is already initialized")
            conn.execute("INSERT INTO state VALUES (1, ?, 0, ?, ?)", (self.project_id, encoded, _timestamp()))
            return self._snapshot(conn)

    def show(self) -> Snapshot:
        with self._transaction() as conn:
            return self._snapshot(conn)

    @staticmethod
    def _require_revision(snapshot: Snapshot, expected: int) -> None:
        if type(expected) is not int or expected != snapshot.revision:
            raise StateError("CONFLICT", "state revision changed")

    @staticmethod
    def _require_owner(snapshot: Snapshot, ownership: Ownership) -> None:
        if not isinstance(ownership, Ownership) or ownership not in snapshot.ownership:
            raise StateError("STALE_OWNER", "work-unit ownership has changed")

    def update(self, expected_revision: int, payload: dict, *, ownership: Ownership | None = None) -> Snapshot:
        encoded = _encode(payload)
        proposed = json.loads(encoded)
        with self._transaction(write=True) as conn:
            current = self._snapshot(conn)
            self._require_revision(current, expected_revision)
            if ownership is not None:
                self._require_owner(current, ownership)
                current_units = current.payload.get("work_units", {})
                if "work_units" not in proposed or ownership.unit not in proposed["work_units"]:
                    raise StateError("OWNERSHIP", "the owned work unit must be preserved")
                permitted = dict(current.payload)
                permitted["work_units"] = {**current_units, ownership.unit: proposed["work_units"][ownership.unit]}
                # Compare canonical JSON so Python's equal bool/int values cannot bypass scope.
                if _encode(permitted) != encoded:
                    raise StateError("OWNERSHIP", "writer attempted to modify unowned state")
            elif current.ownership:
                raise StateError("OWNERSHIP", "active writers require a matching fence")
            cursor = conn.execute(
                "UPDATE state SET revision = revision + 1, payload = ?, updated_at = ? WHERE singleton = 1 AND revision = ?",
                (encoded, _timestamp(), expected_revision),
            )
            if cursor.rowcount != 1:
                raise StateError("CONFLICT", "state revision changed")
            return self._snapshot(conn)

    def claim(self, unit: str, actor: str) -> Ownership:
        unit, actor = _identifier(unit), _identifier(actor)
        with self._transaction(write=True) as conn:
            current = self._snapshot(conn)
            if unit not in current.payload.get("work_units", {}):
                raise StateError("INVALID", "work unit is undeclared")
            existing = conn.execute("SELECT actor, fence FROM ownership WHERE unit = ?", (unit,)).fetchone()
            if existing is not None and existing[0] is not None:
                raise StateError("OWNERSHIP", "work unit already has an active writer")
            fence = 1 if existing is None else existing[1] + 1
            conn.execute(
                "INSERT INTO ownership VALUES (?, ?, ?) ON CONFLICT(unit) DO UPDATE SET actor=excluded.actor, fence=excluded.fence",
                (unit, actor, fence),
            )
            self._advance(conn)
            return Ownership(self.project_id, unit, actor, fence)

    def transfer(self, ownership: Ownership, new_actor: str) -> Ownership:
        actor = _identifier(new_actor)
        return self._change_owner(ownership, actor)

    def release(self, ownership: Ownership) -> None:
        self._change_owner(ownership, None)

    def _change_owner(self, ownership: Ownership, actor: str | None) -> Ownership | None:
        with self._transaction(write=True) as conn:
            self._require_owner(self._snapshot(conn), ownership)
            fence = ownership.fence + 1
            conn.execute("UPDATE ownership SET actor = ?, fence = ? WHERE unit = ?", (actor, fence, ownership.unit))
            self._advance(conn)
            return Ownership(self.project_id, ownership.unit, actor, fence) if actor is not None else None

    @staticmethod
    def _advance(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE state SET revision = revision + 1, updated_at = ? WHERE singleton = 1", (_timestamp(),))

    def checkpoint(self, expected_revision: int, *, label: str, ownership: Ownership | None = None) -> Snapshot:
        label = _identifier(label)
        with self._transaction(write=True) as conn:
            current = self._snapshot(conn)
            self._require_revision(current, expected_revision)
            if ownership is not None:
                self._require_owner(current, ownership)
            elif current.ownership:
                raise StateError("OWNERSHIP", "active writers require a matching fence")
            if conn.execute("SELECT count(*) FROM checkpoints").fetchone()[0] >= MAX_CHECKPOINTS:
                raise StateError("LIMIT", "checkpoint limit reached")
            try:
                conn.execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?)",
                             (current.revision, label, _encode(current.payload), current.updated_at, _timestamp()))
            except sqlite3.IntegrityError as exc:
                raise StateError("CONFLICT", "checkpoint label already exists at this revision") from exc
            return current

    def read_checkpoint(self, revision: int, label: str) -> Snapshot:
        """Read historical compact state without recreating prior writer authority."""
        if type(revision) is not int or revision < 0:
            raise StateError("INVALID", "invalid checkpoint revision")
        label = _identifier(label)
        with self._transaction() as conn:
            self._snapshot(conn)
            row = conn.execute("SELECT payload, updated_at FROM checkpoints WHERE revision = ? AND label = ?",
                               (revision, label)).fetchone()
            if row is None:
                raise StateError("MISSING", "checkpoint does not exist")
            return Snapshot(self.project_id, revision, self._decode(row[0]), (), row[1])

    def persist_observation(
        self, expected_revision: int, session: EvidenceSession, collection: EvidenceCollection,
        current: CandidateSnapshot, *, ownership: Ownership | None = None,
    ) -> StoredObservationClaim:
        """Append metadata against the host's freshly sampled candidate without storing output or authority."""
        from runtime.evidence import (
            CandidateSnapshot, EvidenceCollection, EvidenceError, EvidenceSession,
            Freshness, ObservedEvidence, candidate_project_id,
        )

        if (type(session) is not EvidenceSession or type(collection) is not EvidenceCollection
                or type(collection.receipt) is not ObservedEvidence or type(current) is not CandidateSnapshot):
            raise StateError("INVALID", "expected a same-session runtime observation")
        receipt = collection.receipt
        if session.validate_observation(receipt, current, collection.artifact) is not Freshness.CURRENT:
            raise StateError("INVALID", "runtime observation could not be reconciled")

        evidence_id = _identifier(receipt.evidence_id)
        requirements = json.dumps(receipt.requirement_ids, ensure_ascii=True, separators=(",", ":"))
        with self._transaction(write=True) as conn:
            snapshot = self._snapshot(conn)
            self._require_revision(snapshot, expected_revision)
            try:
                project_id = candidate_project_id(self._roots[1])
            except EvidenceError as exc:
                raise StateError("FOREIGN", "observation worktree identity is unavailable") from exc
            if current.project_id != project_id:
                raise StateError("FOREIGN", "runtime observation belongs to a different worktree")
            if ownership is not None:
                self._require_owner(snapshot, ownership)
                if receipt.actor_id != ownership.actor:
                    raise StateError("OWNERSHIP", "observation actor does not match the current owner")
            elif snapshot.ownership:
                raise StateError("OWNERSHIP", "active writers require a matching fence")
            if conn.execute("SELECT 1 FROM observations WHERE evidence_id = ?", (evidence_id,)).fetchone():
                raise StateError("CONFLICT", "observation ID already exists")
            if conn.execute("SELECT count(*) FROM observations").fetchone()[0] >= MAX_OBSERVATIONS:
                raise StateError("LIMIT", "observation limit reached")
            revision = snapshot.revision + 1
            claim = StoredObservationClaim(
                evidence_id, revision, current.fingerprint, receipt.artifact_sha256, receipt.exit_code,
                _identifier(receipt.actor_id), _identifier(receipt.role), receipt.requirement_ids,
            )
            conn.execute(
                "INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (claim.evidence_id, revision, claim.candidate_sha256, claim.artifact_sha256,
                 claim.exit_code, claim.actor_id, claim.role, requirements),
            )
            self._advance(conn)
            return claim

    def read_observation_claim(self, evidence_id: str) -> StoredObservationClaim:
        """Read historical metadata as a claim, without establishing current evidence."""
        evidence_id = _identifier(evidence_id)
        with self._transaction() as conn:
            snapshot = self._snapshot(conn)
            if self._version(conn)[0] == 1:
                raise StateError("MISSING", "stored observation does not exist")
            row = conn.execute(
                "SELECT evidence_id, state_revision, candidate_sha256, artifact_sha256, exit_code, actor_id, role, "
                "requirement_ids FROM observations WHERE evidence_id = ?", (evidence_id,),
            ).fetchone()
            if row is None:
                raise StateError("MISSING", "stored observation does not exist")
            try:
                evidence_id, revision, candidate_sha256, artifact_sha256, exit_code, actor_id, role, encoded = row
                if (type(revision) is not int or not 1 <= revision <= snapshot.revision
                        or type(exit_code) is not int or not _SHA256.fullmatch(candidate_sha256)
                        or not _SHA256.fullmatch(artifact_sha256) or len(encoded) > MAX_STATE_BYTES):
                    raise ValueError("invalid observed metadata")
                requirements = json.loads(encoded)
                if not isinstance(requirements, list) or not 1 <= len(requirements) <= 128:
                    raise ValueError("invalid requirement IDs")
                claim = StoredObservationClaim(
                    evidence_id, revision, candidate_sha256, artifact_sha256,
                    exit_code, _identifier(actor_id), _identifier(role), tuple(map(_identifier, requirements)),
                )
                if len(set(claim.requirement_ids)) != len(claim.requirement_ids):
                    raise ValueError("duplicate requirement IDs")
            except (TypeError, ValueError, StateError, RecursionError) as exc:
                raise StateError("CORRUPT", "stored observation metadata is invalid") from exc
            return claim

    def export(self) -> bytes:
        snapshot = self.show()
        document = {
            "schema_version": EXPORT_SCHEMA_VERSION, "project_id": snapshot.project_id,
            "revision": snapshot.revision, "payload": snapshot.payload, "updated_at": snapshot.updated_at,
        }
        return (json.dumps(document, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
                + "\n").encode("ascii")

    def backup(self, label: str) -> Path:
        """Create a private, WAL-consistent snapshot. Resume requires fresh evidence checks."""
        destination = self.path.with_name(f"backup-{_identifier(label)}.db")
        with self._connection() as source:
            version = self._version(source)
            if version == (1, APPLICATION_ID):
                self._require_v1_schema(source)
            elif version != (SCHEMA_VERSION, APPLICATION_ID):
                raise StateError("VERSION", "unsupported state database schema")
            self._snapshot(source)
            try:
                descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                raise StateError("CONFLICT", "backup label already exists") from exc
            os.close(descriptor)
            target = None
            deadline = monotonic() + 5

            def progress(status: int, remaining: int, total: int) -> None:
                if monotonic() >= deadline:
                    raise StateError("BUSY", "state backup timed out")

            try:
                target = sqlite3.connect(f"{destination.as_uri()}?mode=rw", uri=True, timeout=BUSY_MS / 1000)
                source.backup(target, pages=32, progress=progress, sleep=0.05)
            except BaseException:
                if target is not None:
                    target.close()
                    target = None
                destination.unlink(missing_ok=True)
                raise
            finally:
                if target is not None:
                    target.close()
        return destination
