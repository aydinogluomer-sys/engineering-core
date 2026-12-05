"""Versioned input and output contract for the installed CLI."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


SCHEMA_VERSION = 1
MAX_DOCUMENT_BYTES = 64 * 1024
MAX_ARGUMENT_BYTES = 4 * 1024
MAX_ARGV_BYTES = 24 * 1024
MAX_ARGV_ITEMS = 128

OPERATIONS = (
    "capabilities", "scan", "run", "state init", "state show", "state update",
    "checkpoint", "handoff export", "handoff import", "verify", "gate",
)


class OperationStatus(str, Enum):
    OK = "OK"
    ERROR = "ERROR"
    TIMEOUT = "TIMEOUT"
    UNAVAILABLE = "UNAVAILABLE"
    DENIED = "DENIED"


class VerificationStatus(str, Enum):
    VERIFIED = "VERIFIED"
    UNVERIFIED = "UNVERIFIED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"


class RequestError(ValueError):
    """Invalid input. Messages contain fixed diagnostics and no request data."""


@dataclass(frozen=True)
class Request:
    operation: str
    arguments: Mapping[str, object]


@dataclass(frozen=True)
class Response:
    operation: str
    operation_status: OperationStatus
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    process_exit_code: int | None = None
    run_id: str | None = None
    duration_ms: int | None = None
    findings: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    summary: tuple[str, ...] = ()
    omitted_lines: int = 0
    truncated: bool = False
    limitations: tuple[str, ...] = ()
    next_action: str | None = None
    data: Mapping[str, object] = field(default_factory=dict)
    invalid_request: bool = False

    def __post_init__(self) -> None:
        if self.verification_status == VerificationStatus.VERIFIED and (
            self.operation_status != OperationStatus.OK or self.invalid_request
            or self.process_exit_code not in (None, 0)
        ):
            raise ValueError("verified responses require a successful operation")

    @property
    def exit_code(self) -> int:
        if self.invalid_request:
            return 2
        if (self.operation_status == OperationStatus.DENIED
                or self.verification_status == VerificationStatus.BLOCKED):
            return 3
        if self.verification_status == VerificationStatus.FAILED:
            return 4
        if self.operation_status == OperationStatus.ERROR:
            return 6
        if self.operation_status in (OperationStatus.TIMEOUT, OperationStatus.UNAVAILABLE):
            return 5
        if self.operation in ("gate", "verify") and self.verification_status != VerificationStatus.VERIFIED:
            return 5
        return 0

    def to_bytes(self) -> bytes:
        document = {
            "schema_version": SCHEMA_VERSION,
            "operation": self.operation,
            "operation_status": self.operation_status.value,
            "verification_status": self.verification_status.value,
            "process_exit_code": self.process_exit_code,
            "run_id": self.run_id,
            "duration_ms": self.duration_ms,
            "findings": self.findings,
            "evidence_refs": self.evidence_refs,
            "summary": {
                "lines": self.summary,
                "omitted_lines": self.omitted_lines,
                "truncated": self.truncated,
            },
            "limitations": self.limitations,
            "next_action": self.next_action,
            "data": dict(self.data),
        }
        encoded = (json.dumps(document, allow_nan=False, ensure_ascii=True,
                              separators=(",", ":")) + "\n").encode("ascii")
        if len(encoded) > MAX_DOCUMENT_BYTES:
            raise ValueError("response exceeds byte limit")
        return encoded


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise RequestError("duplicate JSON object key")
        result[key] = value
    return result


def _nonfinite(token: str) -> None:
    raise RequestError("non-finite JSON number")


def _finite_float(token: str) -> float:
    value = float(token)
    if not isfinite(value):
        raise RequestError("non-finite JSON number")
    return value


def _bounded_text(value: object) -> int:
    if not isinstance(value, str) or "\0" in value:
        raise RequestError("invalid text argument")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise RequestError("invalid text encoding") from exc
    if size > MAX_ARGUMENT_BYTES:
        raise RequestError("argument exceeds byte limit")
    return size


def _absolute_path(value: object) -> str:
    _bounded_text(value)
    if not Path(value).is_absolute():
        raise RequestError("path arguments must be absolute")
    return value


def _argv(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ARGV_ITEMS or not value[0]:
        raise RequestError("invalid argv")
    if sum(_bounded_text(argument) for argument in value) > MAX_ARGV_BYTES:
        raise RequestError("argv exceeds byte limit")
    return tuple(value)


def make_request(operation: object, arguments: object) -> Request:
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise RequestError("unknown operation")
    if not isinstance(arguments, dict):
        raise RequestError("arguments must be an object")
    permitted = {
        "run": {"project_root", "cwd", "argv"},
        "state init": {"project_root", "state_root", "payload"},
        "state show": {"project_root", "state_root"},
        "state update": {"project_root", "state_root", "expected_revision", "payload"},
        "checkpoint": {"project_root", "state_root", "expected_revision", "label"},
        "handoff export": {"project_root", "state_root"},
    }.get(operation, {"project_root"})
    if arguments.keys() - permitted:
        raise RequestError("unknown argument")
    if operation == "run" and arguments.keys() != permitted:
        raise RequestError("run requires project_root, cwd, and argv")
    if operation in ("state init", "state show", "handoff export") and "project_root" not in arguments:
        raise RequestError("state operation requires project_root")
    if operation in ("state update", "checkpoint") and not (permitted - {"state_root"}) <= arguments.keys():
        raise RequestError("state mutation is missing required arguments")
    validated = {}
    for name, value in arguments.items():
        if name == "argv":
            value = _argv(value)
        elif name == "expected_revision":
            if type(value) is not int or not 0 <= value < 2**63:
                raise RequestError("invalid state revision")
        elif name == "payload":
            if not isinstance(value, dict):
                raise RequestError("state payload must be an object")
        elif name == "label":
            _bounded_text(value)
        else:
            value = _absolute_path(value)
        validated[name] = value
    return Request(operation, MappingProxyType(validated))


def parse_request(raw: bytes) -> Request:
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise RequestError("request exceeds byte limit")
    try:
        document = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object,
            parse_constant=_nonfinite, parse_float=_finite_float,
        )
    except RequestError:
        raise
    except (ValueError, RecursionError) as exc:
        raise RequestError("invalid UTF-8 JSON request") from exc
    if not isinstance(document, dict) or document.keys() != {"schema_version", "operation", "arguments"}:
        raise RequestError("invalid request fields")
    version = document["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise RequestError("unsupported request schema version")
    return make_request(document["operation"], document["arguments"])
