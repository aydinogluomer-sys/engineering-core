"""Validate exact, current grants from an authorized host integration."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum
import math
import re
from threading import Lock
import time
from typing import Callable, TypeGuard

from runtime.runner import Invocation


class Category(str, Enum):
    LOCAL_READ = "LOCAL_READ"
    LOCAL_REVERSIBLE = "LOCAL_REVERSIBLE"
    AUTHORIZATION_CHANGE = "AUTHORIZATION_CHANGE"
    BILLING = "BILLING"
    DATA_MIGRATION = "DATA_MIGRATION"
    RELEASE_GATE = "RELEASE_GATE"
    DESTRUCTIVE = "DESTRUCTIVE"
    PRODUCTION_DEPLOYMENT = "PRODUCTION_DEPLOYMENT"
    CREDENTIAL_CHANGE = "CREDENTIAL_CHANGE"
    EXTERNAL_MUTATION = "EXTERNAL_MUTATION"
    HISTORY_REWRITE = "HISTORY_REWRITE"
    UNKNOWN = "UNKNOWN"


class Risk(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    CRITICAL = 4


RISK_FLOORS = {
    Category.LOCAL_READ: Risk.LOW,
    Category.LOCAL_REVERSIBLE: Risk.LOW,
    Category.AUTHORIZATION_CHANGE: Risk.HIGH,
    Category.BILLING: Risk.HIGH,
    Category.DATA_MIGRATION: Risk.HIGH,
    Category.RELEASE_GATE: Risk.HIGH,
    Category.DESTRUCTIVE: Risk.CRITICAL,
    Category.PRODUCTION_DEPLOYMENT: Risk.CRITICAL,
    Category.CREDENTIAL_CHANGE: Risk.CRITICAL,
    Category.EXTERNAL_MUTATION: Risk.CRITICAL,
    Category.HISTORY_REWRITE: Risk.CRITICAL,
}
MAX_CONSUMED_GRANTS = 1024
SHA256 = re.compile(r"[0-9a-f]{64}")


class Source(str, Enum):
    HUMAN = "HUMAN"
    HOST_POLICY = "HOST_POLICY"


@dataclass(frozen=True)
class ActionContext:
    category: Category
    candidate_sha256: str
    enforcement_confirmed: bool
    assessed_risk: Risk = Risk.LOW


@dataclass(frozen=True)
class Approval:
    approval_id: str
    invocation_sha256: str
    category: Category
    candidate_sha256: str
    source: Source
    expires_at: float


def _valid_context(context: object) -> TypeGuard[ActionContext]:
    return (
        type(context) is ActionContext
        and type(context.category) is Category
        and context.category in RISK_FLOORS
        and type(context.candidate_sha256) is str
        and SHA256.fullmatch(context.candidate_sha256) is not None
        and context.enforcement_confirmed is True
        and type(context.assessed_risk) is Risk
    )


def _matches(approval: object, invocation: Invocation, context: ActionContext) -> TypeGuard[Approval]:
    if type(approval) is not Approval:
        return False
    risk = max(context.assessed_risk, RISK_FLOORS[context.category])
    required_sources = (Source.HUMAN,) if risk >= Risk.HIGH else (Source.HUMAN, Source.HOST_POLICY)
    return (
        type(approval.approval_id) is str
        and 0 < len(approval.approval_id) <= 256
        and approval.invocation_sha256 == invocation.fingerprint
        and approval.category is context.category
        and approval.candidate_sha256 == context.candidate_sha256
        and type(approval.source) is Source
        and approval.source in required_sources
        and type(approval.expires_at) in (float, int)
        and math.isfinite(approval.expires_at)
    )


class ApprovalGate:
    """Reusable runner callback owned by the host, with a bounded replay ledger.

    The host supplies both providers. Assessment must classify the actual command,
    including any nested interpreter, and attest to enforcement from host controls.
    Lookup must validate current authority and provenance and return an exact grant.
    Keep this gate for the whole host session. The host owns durable issuance,
    revocation, and replay protection across processes or sessions.
    """

    def __init__(
        self,
        assess: Callable[[Invocation], ActionContext | None],
        lookup: Callable[[Invocation, ActionContext], Approval | None],
    ) -> None:
        self._assess = assess
        self._lookup = lookup
        self._lock = Lock()
        self._used: set[str] = set()
        self._clock_floor = time.time()
        self._monotonic_start = time.monotonic()
        self._wall_start = self._clock_floor

    def __call__(self, invocation: Invocation) -> bool:
        if type(invocation) is not Invocation:
            return False
        try:
            context = self._assess(invocation)
            if not _valid_context(context):
                return False
            approval = self._lookup(invocation, context)
            if not _matches(approval, invocation, context):
                return False
            current = self._assess(invocation)
            if not _valid_context(current) or current != context:
                return False
            with self._lock:
                now = max(self._clock_floor, time.time(),
                          self._wall_start + (time.monotonic() - self._monotonic_start))
                self._clock_floor = now
                if (approval.expires_at <= now or approval.approval_id in self._used
                        or len(self._used) >= MAX_CONSUMED_GRANTS):
                    return False
                self._used.add(approval.approval_id)
                return True
        except Exception:
            # Provider failures and malformed outputs must not grant authority.
            return False
