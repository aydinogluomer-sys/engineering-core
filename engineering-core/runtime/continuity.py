"""Bounded context records and review-only handoff validation."""

from __future__ import annotations

from dataclasses import dataclass
from graphlib import TopologicalSorter
import json
import os
from pathlib import Path
import re
from typing import Callable

from runtime.evidence import _file_entry, _relative_parts
from runtime.runner import _local_path
from runtime.state import MAX_STATE_BYTES, _encode, _reject_duplicate_keys


_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ContextEntry:
    path: str
    first_line: int
    last_line: int
    sha256: str
    reason: str
    source_bytes: int


class ContextManifest:
    """Record host-selected source ranges without collecting source text."""

    def __init__(self, root: Path, *, max_bytes: int, max_lines: int) -> None:
        self.root = _local_path(root)[0]
        if type(max_bytes) is not int or not 0 < max_bytes <= 16 * 1024 * 1024:
            raise ValueError("invalid source byte budget")
        if type(max_lines) is not int or not 0 < max_lines <= 100_000:
            raise ValueError("invalid context line budget")
        self.max_bytes = max_bytes
        self.max_lines = max_lines
        self.entries: list[ContextEntry] = []

    def record(self, path: str, first_line: int, last_line: int, reason: str) -> ContextEntry:
        if (type(first_line) is not int or type(last_line) is not int
                or not 1 <= first_line <= last_line or not reason.strip() or len(reason) > 256
                or len(self.entries) >= 512):
            raise ValueError("invalid source range or manifest capacity exceeded")
        kind, digest, size = _file_entry(self.root, os.fsencode(path), self.max_bytes)
        if kind not in {"file", "executable"} or digest is None:
            raise ValueError("context source must be a regular worktree file")
        entry = ContextEntry(path, first_line, last_line, digest, reason, size)
        for prior in self.entries:
            if (prior.path, prior.first_line, prior.last_line, prior.sha256) == (path, first_line, last_line, digest):
                return prior
        lines = sum(row.last_line - row.first_line + 1 for row in self.entries)
        if (lines + last_line - first_line + 1 > self.max_lines
                or sum(row.source_bytes for row in self.entries) + size > self.max_bytes):
            raise ValueError("context budget exceeded")
        self.entries.append(entry)
        return entry

    def stale(self, entry: ContextEntry) -> bool:
        try:
            kind, digest, _ = _file_entry(self.root, os.fsencode(entry.path), self.max_bytes)
            return kind not in {"file", "executable"} or digest != entry.sha256
        except (OSError, ValueError, RuntimeError):
            return True


@dataclass(frozen=True)
class TeamUnit:
    dependencies: tuple[str, ...]
    requirements: tuple[str, ...]
    paths: tuple[str, ...]


def validate_team_plan(units: dict[str, TeamUnit], required: frozenset[str]) -> tuple[str, ...]:
    """Reconcile normalized compiler output before using transactional ownership."""
    if not units or len(units) > 256 or not required:
        raise ValueError("team plan must declare bounded work and requirements")
    for unit in units.values():
        if (type(unit) is not TeamUnit or not unit.requirements or not unit.paths
                or not set(unit.dependencies) <= units.keys()
                or not set(unit.requirements) <= required):
            raise ValueError("undeclared dependency, requirement or work surface")
        for path in unit.paths:
            _relative_parts(os.fsencode(path))
    if {requirement for unit in units.values() for requirement in unit.requirements} != required:
        raise ValueError("team plan does not cover every requirement")
    return tuple(TopologicalSorter({name: unit.dependencies for name, unit in units.items()}).static_order())


def assert_disjoint_surfaces(units: tuple[TeamUnit, ...]) -> None:
    prior_paths: list[str] = []
    for unit in units:
        paths = ["/".join(_relative_parts(os.fsencode(path))).casefold() for path in unit.paths]
        if any(first == second or first.startswith(second + "/") or second.startswith(first + "/")
               for first in paths for second in prior_paths):
            raise ValueError("parallel units have overlapping work surfaces")
        prior_paths.extend(paths)


def reconcile_handoff(
    raw: bytes, *, project_id: str, revision: int, candidate_sha256: str, spec_sha256: str,
    authenticate: Callable[[bytes, dict], bool],
) -> dict:
    """Validate a proposal without writing state, executing fields or transferring proof."""
    if type(raw) is not bytes or len(raw) > MAX_STATE_BYTES + 1024:
        raise ValueError("handoff exceeds the input limit")
    try:
        document = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        if (type(document) is not dict or set(document) != {
                "schema_version", "project_id", "revision", "payload", "updated_at"}
                or type(document["schema_version"]) is not int or document["schema_version"] != 1
                or document["project_id"] != project_id or type(document["revision"]) is not int
                or document["revision"] != revision or type(document["updated_at"]) is not str):
            raise ValueError("handoff identity or version mismatch")
        payload = json.loads(_encode(document["payload"]))
        if (not _SHA256.fullmatch(candidate_sha256) or not _SHA256.fullmatch(spec_sha256)
                or payload.get("candidate_hash") != candidate_sha256 or payload.get("spec_hash") != spec_sha256):
            raise ValueError("handoff candidate or specification is stale")
        if authenticate(raw, json.loads(_encode(payload))) is not True:
            raise ValueError("handoff provenance could not be verified")
    except (RuntimeError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("handoff reconciliation failed") from exc
    return {"state": payload, "verification_status": "UNVERIFIED"}
