"""Assess candidate-bound proof using a policy and adapters owned by the host."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import re
from typing import Callable

from runtime.approval import Risk
from runtime.capabilities import CapabilityStatus
from runtime.contract import OperationStatus, Response, VerificationStatus
from runtime.evidence import CandidateSnapshot, Freshness


POLICY_VERSION = 1
MAX_CHECKS = 64
MAX_REQUIREMENTS = 256
_ID = re.compile(r"[A-Za-z0-9._:-]{1,80}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PATH_BYTES = re.compile(r"(?:[0-9a-f]{2}){1,4096}")


class GateKind(str, Enum):
    PHASE = "PHASE"
    RELEASE = "RELEASE"


class CheckKind(str, Enum):
    TEST = "TEST"
    NEGATIVE = "NEGATIVE"
    COVERAGE = "COVERAGE"
    QA = "QA"
    AUDIT = "AUDIT"
    INTEGRATION = "INTEGRATION"
    PROTECTED_CI = "PROTECTED_CI"
    LIVE = "LIVE"


class SemanticOutcome(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"


class CheckStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_RUN = "NOT_RUN"
    STALE = "STALE"
    BLOCKED = "BLOCKED"


_INDEPENDENT = {CheckKind.QA, CheckKind.AUDIT}
_IMPLEMENTATION_PROOF = {CheckKind.TEST, CheckKind.INTEGRATION, CheckKind.PROTECTED_CI}
_RELEASE_FLOOR = {
    CheckKind.COVERAGE, CheckKind.QA, CheckKind.AUDIT, CheckKind.NEGATIVE,
    CheckKind.INTEGRATION, CheckKind.PROTECTED_CI,
}


@dataclass(frozen=True)
class RequiredCheck:
    check_id: str
    acceptance_sha256: str
    requirement_ids: tuple[str, ...]
    kind: CheckKind
    capability: str | None = None


@dataclass(frozen=True)
class GatePolicy:
    """Closed check set derived by the host from the authorized specification."""

    version: int
    kind: GateKind
    spec_sha256: str
    policy_sha256: str
    check_config_sha256: str
    oracle_sha256: str
    requirements: tuple[str, ...]
    checks: tuple[RequiredCheck, ...]
    minimum_risk: Risk = Risk.LOW
    require_live: bool = False


@dataclass(frozen=True)
class GateContext:
    risk: Risk
    scope_complete: bool
    action_allowed: bool
    capabilities: tuple[tuple[str, CapabilityStatus], ...]
    writer_ids: tuple[str, ...]
    blocking_findings: tuple[str, ...] = ()
    live_authorized: bool = False


@dataclass(frozen=True)
class CheckAttestation:
    """A trusted adapter's authenticated and semantically assessed observation."""

    check_id: str
    candidate_sha256: str
    acceptance_sha256: str
    requirement_ids: tuple[str, ...]
    outcome: SemanticOutcome
    freshness: Freshness
    actor_id: str
    stage_id: str
    provider_id: str
    evidence_refs: tuple[str, ...]
    stage_input_sha256: str | None = None
    stage_output_sha256: str | None = None


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    kind: CheckKind
    status: CheckStatus
    reason: str
    actor_id: str | None = None
    stage_id: str | None = None
    provider_id: str | None = None
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateReport:
    verdict: VerificationStatus
    kind: GateKind | None
    candidate_sha256: str | None
    checks: tuple[CheckResult, ...] = ()
    findings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    def to_response(self, operation: str = "gate") -> Response:
        if operation not in ("gate", "verify"):
            raise ValueError("unsupported gate operation")
        summary_status = {
            VerificationStatus.VERIFIED: "VERIFIED",
            VerificationStatus.BLOCKED: "BLOCKED",
            VerificationStatus.FAILED: "NOT_VERIFIED",
            VerificationStatus.UNVERIFIED: "NOT_VERIFIED",
        }[self.verdict]
        return Response(
            operation, OperationStatus.OK, self.verdict, findings=self.findings,
            limitations=self.limitations,
            evidence_refs=tuple(dict.fromkeys(ref for check in self.checks for ref in check.evidence_refs)),
            data={
                "gate_kind": self.kind,
                "candidate_sha256": self.candidate_sha256,
                "execution_summary_status": summary_status,
                "checks": tuple({
                    "check_id": check.check_id, "kind": check.kind, "status": check.status,
                    "reason": check.reason, "actor_id": check.actor_id, "stage_id": check.stage_id,
                    "provider_id": check.provider_id, "evidence_refs": check.evidence_refs,
                } for check in self.checks),
            },
        )


Authenticator = Callable[[RequiredCheck, CandidateSnapshot], CheckAttestation | None]


def _matches(pattern: re.Pattern, value: object) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _ids(values: object, maximum: int, *, required: bool = True) -> bool:
    return (
        type(values) is tuple and (not required or bool(values)) and len(values) <= maximum
        and all(_matches(_ID, part) for part in values) and len(set(values)) == len(values)
    )


def _valid_check(check: object) -> bool:
    return (
        type(check) is RequiredCheck and _matches(_ID, check.check_id)
        and _matches(_SHA256, check.acceptance_sha256) and _ids(check.requirement_ids, MAX_REQUIREMENTS)
        and type(check.kind) is CheckKind
        and (check.capability is None or _matches(_ID, check.capability))
    )


def _valid_policy(policy: object) -> bool:
    if not (
        type(policy) is GatePolicy and type(policy.version) is int and policy.version == POLICY_VERSION
        and type(policy.kind) is GateKind and type(policy.minimum_risk) is Risk
        and type(policy.require_live) is bool and _ids(policy.requirements, MAX_REQUIREMENTS)
        and all(_matches(_SHA256, digest) for digest in (
            policy.spec_sha256, policy.policy_sha256, policy.check_config_sha256, policy.oracle_sha256,
        ))
        and type(policy.checks) is tuple and 0 < len(policy.checks) <= MAX_CHECKS
        and all(_valid_check(check) for check in policy.checks)
    ):
        return False
    kinds = {check.kind for check in policy.checks}
    return (
        len({check.check_id for check in policy.checks}) == len(policy.checks)
        and {req for check in policy.checks for req in check.requirement_ids} == set(policy.requirements)
        and (policy.kind is not GateKind.RELEASE or _RELEASE_FLOOR <= kinds)
        and (not policy.require_live or CheckKind.LIVE in kinds)
    )


def _candidate_binding(current: object, policy: GatePolicy) -> str | None:
    if not (
        type(current) is CandidateSnapshot and _matches(_HEAD, current.head)
        and all(_matches(_SHA256, digest) for digest in (
            current.project_id, current.git_sha256, current.index_sha256, current.worktree_sha256,
        ))
        and type(current.path_count) is int and 0 <= current.path_count
        and type(current.link_count) is int and 0 <= current.link_count <= current.path_count
        and type(current.bindings) is tuple and len(current.bindings) == 4
    ):
        return None
    expected = {
        "spec": policy.spec_sha256, "policy": policy.policy_sha256,
        "check_config": policy.check_config_sha256, "oracle": policy.oracle_sha256,
    }
    for binding in current.bindings:
        if type(binding) is not tuple or len(binding) != 3:
            return None
        key, path, digest = binding
        if (type(key) is not str or key not in expected or not _matches(_PATH_BYTES, path)
                or not _matches(_SHA256, digest) or expected.pop(key) != digest):
            return None
    return current.fingerprint


def _valid_context(context: object) -> bool:
    return (
        type(context) is GateContext and type(context.risk) is Risk
        and type(context.scope_complete) is bool and type(context.action_allowed) is bool
        and type(context.live_authorized) is bool
        and _ids(context.writer_ids, 256, required=False)
        and _ids(context.blocking_findings, 64, required=False)
        and type(context.capabilities) is tuple and len(context.capabilities) <= 64
        and all(type(pair) is tuple and len(pair) == 2 and _matches(_ID, pair[0])
                and type(pair[1]) is CapabilityStatus for pair in context.capabilities)
        and len(dict(context.capabilities)) == len(context.capabilities)
    )


def _valid_attestation(proof: object, check: RequiredCheck) -> bool:
    return (
        type(proof) is CheckAttestation and proof.check_id == check.check_id
        and _matches(_SHA256, proof.candidate_sha256) and _matches(_SHA256, proof.acceptance_sha256)
        and _ids(proof.requirement_ids, MAX_REQUIREMENTS)
        and type(proof.outcome) is SemanticOutcome and type(proof.freshness) is Freshness
        and all(_matches(_ID, value) for value in (proof.actor_id, proof.stage_id, proof.provider_id))
        and _ids(proof.evidence_refs, 2)
        and all(value is None or _matches(_SHA256, value) for value in (
            proof.stage_input_sha256, proof.stage_output_sha256,
        ))
    )


def _assess_check(
    check: RequiredCheck, current: CandidateSnapshot, fingerprint: str, context: GateContext,
    capabilities: dict[str, CapabilityStatus], authenticate: Authenticator | None,
) -> CheckResult:
    result = CheckResult(check.check_id, check.kind, CheckStatus.BLOCKED, "required proof unavailable")
    if check.capability is not None and capabilities.get(check.capability) is not CapabilityStatus.AVAILABLE:
        return replace(result, reason="required capability unavailable")
    if check.kind is CheckKind.LIVE and not context.live_authorized:
        return replace(result, reason="live verification authority unavailable")
    if authenticate is None:
        return replace(result, reason="trusted proof adapter unavailable")
    try:
        proof = authenticate(check, current)
    except Exception:
        return replace(result, reason="trusted proof adapter failed")
    if proof is None:
        if check.kind in _INDEPENDENT:
            return replace(result, reason="required independent proof unavailable")
        return replace(result, status=CheckStatus.NOT_RUN, reason="current proof missing")
    if not _valid_attestation(proof, check):
        return replace(result, reason="invalid trusted attestation")
    result = replace(result, actor_id=proof.actor_id, stage_id=proof.stage_id,
                     provider_id=proof.provider_id, evidence_refs=proof.evidence_refs)
    if (proof.candidate_sha256 != fingerprint or proof.acceptance_sha256 != check.acceptance_sha256
            or set(proof.requirement_ids) != set(check.requirement_ids) or proof.freshness is Freshness.STALE):
        return replace(result, status=CheckStatus.STALE, reason="proof no longer matches the required candidate or acceptance")
    if proof.freshness is Freshness.BLOCKED:
        return replace(result, reason="evidence authentication blocked")
    if check.kind in _INDEPENDENT:
        if not context.writer_ids or proof.actor_id in context.writer_ids:
            return replace(result, reason="independent actor could not be established")
        if proof.stage_input_sha256 != fingerprint or proof.stage_output_sha256 != fingerprint:
            return replace(result, status=CheckStatus.STALE, reason="independent stage did not review an unchanged candidate")
    if proof.outcome is SemanticOutcome.FAIL:
        return replace(result, status=CheckStatus.FAIL, reason="required semantic check failed")
    return replace(result, status=CheckStatus.PASS, reason="current authenticated semantic check passed")


def evaluate_gate(
    trusted_policy: GatePolicy, current: CandidateSnapshot, context: GateContext,
    authenticate: Authenticator | None,
) -> GateReport:
    """Evaluate every required check without authorizing or performing release actions.

    Callers must obtain policy, context and authenticated observations from the
    host's trust boundary. The adapter validates provenance and semantic outcomes,
    including live evidence freshness where applicable. JSON claims and local
    child exit observations do not satisfy this adapter's contract.
    """
    if not _valid_policy(trusted_policy):
        return GateReport(VerificationStatus.BLOCKED, None, None, limitations=("invalid trusted gate policy",))
    kind = trusted_policy.kind
    fingerprint = _candidate_binding(current, trusted_policy)
    if fingerprint is None or not _valid_context(context):
        return GateReport(VerificationStatus.BLOCKED, kind, fingerprint,
                          limitations=("invalid trusted candidate binding or gate context",))
    implementation_keys = {
        (requirement, check.acceptance_sha256) for check in trusted_policy.checks
        if check.kind in _IMPLEMENTATION_PROOF for requirement in check.requirement_ids
    }
    review_keys = {
        (requirement, check.acceptance_sha256) for check in trusted_policy.checks
        if check.kind is CheckKind.QA for requirement in check.requirement_ids
    }
    paired_requirements = {requirement for requirement, _ in implementation_keys & review_keys}
    two_key_required = kind is GateKind.RELEASE or max(context.risk, trusted_policy.minimum_risk) >= Risk.MEDIUM
    qa_missing = two_key_required and paired_requirements != set(trusted_policy.requirements)
    capabilities = dict(context.capabilities)
    results = tuple(
        _assess_check(check, current, fingerprint, context, capabilities, authenticate)
        if context.action_allowed else
        CheckResult(check.check_id, check.kind, CheckStatus.BLOCKED, "trusted gate authority unavailable")
        for check in trusted_policy.checks
    )
    qa_actors = {result.actor_id for result in results if result.kind is CheckKind.QA and result.actor_id}
    qa_stages = {result.stage_id for result in results if result.kind is CheckKind.QA and result.stage_id}
    results = tuple(
        replace(result, status=CheckStatus.BLOCKED, reason="release audit reused the QA actor or stage")
        if result.kind is CheckKind.AUDIT and (result.actor_id in qa_actors or result.stage_id in qa_stages)
        else result
        for result in results
    )
    limitations = tuple(
        reason for applicable, reason in (
            (not context.action_allowed, "trusted gate authority unavailable"),
            (qa_missing, "trusted policy lacks paired implementation and independent QA coverage"),
            (bool(context.blocking_findings), "blocking findings remain"),
            (not context.scope_complete, "required implementation scope is incomplete"),
        ) if applicable
    )
    statuses = {result.status for result in results}
    if (not context.action_allowed or qa_missing or context.blocking_findings or CheckStatus.BLOCKED in statuses):
        verdict = VerificationStatus.BLOCKED
    elif CheckStatus.FAIL in statuses:
        verdict = VerificationStatus.FAILED
    elif not context.scope_complete or statuses != {CheckStatus.PASS}:
        verdict = VerificationStatus.UNVERIFIED
    else:
        verdict = VerificationStatus.VERIFIED
    return GateReport(verdict, kind, fingerprint, results, context.blocking_findings, limitations)
