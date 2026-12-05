"""Bind local execution observations to bounded Git worktree snapshots.

Receipts are authenticated only within the collecting host session. They are
independent of semantic check results and do not establish reviewer authority.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
from typing import Callable, Mapping

from runtime.contract import OperationStatus
from runtime.runner import (
    MAX_OUTPUT_BYTES, Invocation, _WINDOWS_DEVICE, _capture, _environment, _group_termination_available,
    _local_path, _terminate, _tool_hash, run,
)


MAX_PATHS = 20_000
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TREE_BYTES = 256 * 1024 * 1024
GIT_TIMEOUT_SECONDS = 5
BINDINGS = frozenset({"spec", "policy", "check_config", "oracle"})
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,128}")
_HEAD = re.compile(rb"[0-9a-f]{40}|[0-9a-f]{64}")
_INDEX_MODES = {b"100644", b"100755", b"120000"}


class EvidenceError(RuntimeError):
    """A generic evidence failure that omits source paths and tool output."""


class Freshness(str, Enum):
    CURRENT = "CURRENT"
    STALE = "STALE"
    BLOCKED = "BLOCKED"


def _fingerprint(value: object) -> str:
    return hashlib.sha256(_encode(value)).hexdigest()


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


@dataclass(frozen=True)
class CandidateSnapshot:
    project_id: str
    git_sha256: str
    head: str
    index_sha256: str
    worktree_sha256: str
    bindings: tuple[tuple[str, str, str], ...]
    path_count: int
    link_count: int = 0

    @property
    def fingerprint(self) -> str:
        return _fingerprint(asdict(self))


@dataclass(frozen=True)
class ObservedEvidence:
    evidence_id: str
    actor_id: str
    role: str
    requirement_ids: tuple[str, ...]
    invocation_sha256: str | None
    executable_sha256: str | None
    environment_sha256: str | None
    cwd_sha256: str | None
    before: CandidateSnapshot
    after: CandidateSnapshot | None
    observed_at: str
    duration_ms: int
    operation_status: OperationStatus
    exit_code: int | None
    artifact_sha256: str | None
    limitations: tuple[str, ...]
    authenticator: str = ""


@dataclass(frozen=True)
class EvidenceCollection:
    receipt: ObservedEvidence
    artifact: bytes | None


def _git_output(tool: Path, root: Path, git_dir: Path, *args: str) -> bytes:
    group_scope = _group_termination_available()
    env = _environment() | {
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    command = [str(tool), "--no-optional-locks", f"--git-dir={git_dir}", f"--work-tree={root}",
               "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
               "-c", f"core.excludesFile={os.devnull}", *args]
    try:
        process = subprocess.Popen(
            command, cwd=root, env=env, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, close_fds=True,
            start_new_session=group_scope,
        )
        try:
            (output, _), issue = _capture(process, GIT_TIMEOUT_SECONDS, lambda: False, group_scope)
        finally:
            try:
                _terminate(process, group_scope)
                process.wait(timeout=0.5)
            finally:
                process.stdout.close()
                process.stderr.close()
        if issue or process.returncode != 0:
            raise EvidenceError("Git metadata query failed or exceeded bounds")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EvidenceError("trusted Git metadata could not be read") from exc
    return bytes(output)


def _records(raw: bytes) -> list[bytes]:
    if not raw:
        return []
    if not raw.endswith(b"\0") or raw.count(b"\0") > MAX_PATHS:
        raise EvidenceError("Git metadata is invalid or exceeds the path limit")
    return raw[:-1].split(b"\0")


def _relative_parts(raw: bytes) -> tuple[str, ...]:
    parts = tuple(os.fsdecode(part) for part in raw.split(b"/"))
    if not parts or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
        raise EvidenceError("unsupported worktree path")
    if os.name == "nt" and any(
        ":" in part or "\\" in part or part.rstrip(" .") != part or _WINDOWS_DEVICE.match(part)
        for part in parts
    ):
        raise EvidenceError("unsupported Windows worktree path")
    return parts


def _stable_file(info: os.stat_result, other: os.stat_result) -> bool:
    return os.path.samestat(info, other) and (
        info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode
    ) == (other.st_size, other.st_mtime_ns, other.st_ctime_ns, other.st_mode)


def _file_entry(root: Path, raw: bytes, byte_budget: int) -> tuple[str, str | None, int]:
    parts = _relative_parts(raw)
    path = root.joinpath(*parts)
    try:
        _local_path(path.parent)
        info = path.lstat()
    except FileNotFoundError:
        return "missing", None, 0
    if stat.S_ISLNK(info.st_mode):
        value = os.fsencode(os.readlink(path))
        if len(value) > byte_budget or not _stable_file(info, path.lstat()):
            raise EvidenceError("worktree link changed or exceeded the snapshot budget")
        return "link", hashlib.sha256(value).hexdigest(), len(value)
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise EvidenceError("unsupported worktree file type")
    if info.st_size > byte_budget:
        raise EvidenceError("worktree snapshot exceeded its file or byte limit")
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    used = 0
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not os.path.samestat(info, opened)
                or (info.st_size, info.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns)):
            raise EvidenceError("worktree file identity changed")
        while chunk := stream.read(65536):
            used += len(chunk)
            if used > byte_budget:
                raise EvidenceError("worktree snapshot exceeded its file or byte limit")
            digest.update(chunk)
        if not _stable_file(opened, os.fstat(stream.fileno())):
            raise EvidenceError("worktree file changed while reading")
    if not _stable_file(info, path.lstat()):
        raise EvidenceError("worktree file identity changed")
    kind = "executable" if os.name != "nt" and info.st_mode & 0o111 else "file"
    return kind, digest.hexdigest(), used


def _index_paths(raw: bytes) -> set[bytes]:
    result = set()
    for record in _records(raw):
        header, sep, path = record.partition(b"\t")
        fields = header.split(b" ")
        if (not sep or len(fields) != 3 or fields[0] not in _INDEX_MODES
                or not _HEAD.fullmatch(fields[1]) or fields[2] != b"0" or path in result):
            raise EvidenceError("submodules, merge conflicts, or invalid index entries are unsupported")
        result.add(path)
    return result


def _project_id(root: Path, info: os.stat_result) -> str:
    return _fingerprint((os.path.normcase(str(root)), info.st_dev, info.st_ino))


def candidate_project_id(root: Path) -> str:
    """Return the same canonical, filesystem-bound identity used by snapshots."""
    try:
        root, info = _local_path(Path(root))
        if not stat.S_ISDIR(info.st_mode):
            raise EvidenceError("candidate worktree must be a directory")
        return _project_id(root, info)
    except (OSError, ValueError) as exc:
        raise EvidenceError("candidate worktree identity could not be established") from exc


def snapshot_candidate(
    root: Path, *, git: Path, git_sha256: str, bindings: Mapping[str, str],
) -> CandidateSnapshot:
    """Read an exact candidate from a trusted local Git worktree root."""
    if not isinstance(git_sha256, str) or not _SHA256.fullmatch(git_sha256):
        raise EvidenceError("Git executable identity is missing")
    if bindings.keys() != BINDINGS or any(not isinstance(name, str) or not name for name in bindings.values()):
        raise EvidenceError("all four evidence bindings must name worktree files")
    try:
        root, root_info = _local_path(Path(root))
        git, git_info = _local_path(Path(git))
        if (not stat.S_ISDIR(root_info.st_mode) or git.is_relative_to(root)
                or _tool_hash(git, git_info) != git_sha256):
            raise EvidenceError("Git executable or worktree is outside the declared trust scope")
        git_dir, git_info_dir = _local_path(root / ".git")
        if not stat.S_ISDIR(git_info_dir.st_mode):
            raise EvidenceError("redirected and linked Git metadata require a protected host snapshot")
        for name in (b"commondir", b"objects/info/alternates", b"objects/info/http-alternates"):
            kind, _, _ = _file_entry(git_dir, name, MAX_FILE_BYTES)
            if kind != "missing":
                raise EvidenceError("redirected Git metadata require a protected host snapshot")

        def git_file_entries() -> tuple[tuple[str, str | None, int], ...]:
            entries = tuple(_file_entry(git_dir, name, MAX_FILE_BYTES) for name in
                            (b"index", b"config", b"config.worktree", b"HEAD", b"info/exclude"))
            if any(kind not in {"file", "executable", "missing"} for kind, _, _ in entries):
                raise EvidenceError("linked Git metadata require a protected host snapshot")
            return entries

        git_files_before = git_file_entries()
        for config, file_entry in zip(("config", "config.worktree"), git_files_before[1:3]):
            if file_entry[0] == "missing":
                continue
            keys = _git_output(git, root, git_dir, "config", "--no-includes", "--null",
                               "--name-only", "--file", str(git_dir / config), "--list")
            if any(key.lower().startswith((b"include.", b"includeif.")) for key in _records(keys)):
                raise EvidenceError("external Git configuration includes require a protected host snapshot")
        reported = _git_output(git, root, git_dir, "rev-parse", "--show-toplevel")
        expected_root, expected_info = _local_path(Path(os.fsdecode(reported.rstrip(b"\r\n"))))
        if expected_root != root or not os.path.samestat(expected_info, root_info):
            raise EvidenceError("candidate path must be the worktree root")

        def metadata() -> tuple[bytes, bytes, bytes, tuple[tuple[str, str | None, int], ...]]:
            return (
                _git_output(git, root, git_dir, "rev-parse", "--verify", "HEAD^{commit}").rstrip(b"\r\n"),
                _git_output(git, root, git_dir, "ls-files", "--stage", "--full-name", "-z"),
                _git_output(git, root, git_dir, "ls-files", "--others", "--exclude-standard", "--full-name", "-z"),
                git_file_entries(),
            )

        head, index, others, git_files = metadata()
        if git_files != git_files_before:
            raise EvidenceError("Git metadata changed before candidate read")
        if not _HEAD.fullmatch(head):
            raise EvidenceError("candidate HEAD is invalid")
        tracked = _index_paths(index)
        untracked = set(_records(others))
        bound_paths = {key: os.fsencode(value) for key, value in bindings.items()}
        paths = tracked | untracked | set(bound_paths.values())
        if len(paths) > MAX_PATHS:
            raise EvidenceError("worktree snapshot exceeds path limit")
        if os.name == "nt":
            normalized = {os.path.normcase(os.fsdecode(raw)) for raw in paths}
            if len(paths) != len(normalized):
                raise EvidenceError("ambiguous case-insensitive worktree paths")
        manifest = []
        by_path = {}
        byte_budget = MAX_TREE_BYTES
        for raw in sorted(paths):
            kind, digest, used = _file_entry(root, raw, min(byte_budget, MAX_FILE_BYTES))
            byte_budget -= used
            by_path[raw] = kind, digest
            scope = "index" if raw in tracked else "untracked" if raw in untracked else "binding"
            manifest.append((raw.hex(), scope, kind, digest))
        bound = []
        for key, raw in sorted(bound_paths.items()):
            kind, digest = by_path[raw]
            if kind not in {"file", "executable"}:
                raise EvidenceError("evidence binding is missing or is not a regular file")
            bound.append((key, raw.hex(), digest))
        if metadata() != (head, index, others, git_files):
            raise EvidenceError("Git metadata changed while reading candidate bytes")
        if (not _stable_file(git_info, git.lstat())
                or not os.path.samestat(root_info, root.lstat())
                or not os.path.samestat(git_info_dir, git_dir.lstat())):
            raise EvidenceError("Git executable or worktree identity changed while reading")
    except (OSError, UnicodeError, ValueError) as exc:
        raise EvidenceError("candidate snapshot could not be established") from exc
    project_id = _project_id(root, root_info)
    index_hash = _fingerprint((hashlib.sha256(index).hexdigest(), git_files[0]))
    link_count = sum(kind == "link" for kind, _ in by_path.values())
    return CandidateSnapshot(project_id, git_sha256, head.decode("ascii"), index_hash,
                             _fingerprint((manifest, git_files[1:])), tuple(bound), len(paths), link_count)


class EvidenceSession:
    """Collect and validate receipts in one trusted host process."""

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)

    def _authenticate(self, receipt: ObservedEvidence) -> str:
        return hmac.digest(self._key, _encode(asdict(replace(receipt, authenticator=""))), "sha256").hex()

    def collect(
        self, root: Path, cwd: Path, argv: tuple[str, ...], *,
        git: Path, git_sha256: str, bindings: Mapping[str, str],
        trusted_tools: Mapping[Path, str], authorize: Callable[[Invocation], bool],
        requirement_ids: tuple[str, ...], actor_id: str, role: str,
        timeout: float = 30, require_tree_termination: bool = False,
        cancelled: Callable[[], bool] = lambda: False, sensitive_values: tuple[str, ...] = (),
    ) -> EvidenceCollection:
        """Run an authorized check and attest to observed facts, never semantic PASS."""
        ids = (actor_id, role, *requirement_ids)
        if (not 1 <= len(requirement_ids) <= 128 or len(set(requirement_ids)) != len(requirement_ids)
                or any(not isinstance(item, str) or not _IDENTIFIER.fullmatch(item) for item in ids)):
            raise EvidenceError("invalid evidence observation identifiers")
        stable_bindings = dict(bindings)
        before = snapshot_candidate(root, git=git, git_sha256=git_sha256, bindings=stable_bindings)
        invocation = None

        def authorize_observation(request: Invocation) -> bool:
            nonlocal invocation
            invocation = request
            return authorize(request)

        result = run(root, cwd, argv, trusted_tools=trusted_tools, authorize=authorize_observation,
                     timeout=timeout, require_tree_termination=require_tree_termination,
                     cancelled=cancelled, secrets=sensitive_values)
        limitations = (*result.limitations, "Ignored byte paths require explicit trusted bindings.",
                       "Same-session receipts do not establish independently trusted verification.")
        try:
            after = snapshot_candidate(root, git=git, git_sha256=git_sha256, bindings=stable_bindings)
        except EvidenceError:
            after = None
            limitations += ("Post-execution candidate could not be established.",)
        receipt = ObservedEvidence(
            secrets.token_hex(16), actor_id, role, requirement_ids,
            invocation.fingerprint if invocation else None,
            invocation.executable_sha256 if invocation else None,
            invocation.environment_sha256 if invocation else None,
            _fingerprint(str(invocation.cwd)) if invocation else None,
            before, after, datetime.now(timezone.utc).isoformat(), result.duration_ms,
            result.operation_status, result.process_exit_code, result.output_sha256, limitations,
        )
        artifact = result.redacted_output if result.output_sha256 is not None else None
        return EvidenceCollection(replace(receipt, authenticator=self._authenticate(receipt)), artifact)

    def validate_observation(
        self, receipt: ObservedEvidence, current: CandidateSnapshot, artifact: bytes | None,
    ) -> Freshness:
        """Confirm artifact bytes, receipt integrity and current exact-candidate freshness."""
        if type(receipt) is not ObservedEvidence or type(current) is not CandidateSnapshot:
            return Freshness.BLOCKED
        try:
            authentic = hmac.compare_digest(receipt.authenticator, self._authenticate(receipt))
        except (TypeError, ValueError, RecursionError):
            return Freshness.BLOCKED
        if (not authentic or receipt.after is None or not isinstance(artifact, bytes)
                or len(artifact) > MAX_OUTPUT_BYTES or receipt.operation_status != OperationStatus.OK
                or receipt.exit_code is None or receipt.artifact_sha256 != hashlib.sha256(artifact).hexdigest()):
            return Freshness.BLOCKED
        if receipt.before != receipt.after or receipt.after != current:
            return Freshness.STALE
        # Link text is captured. Resolving a target would exceed the path boundary.
        return Freshness.BLOCKED if current.link_count else Freshness.CURRENT
