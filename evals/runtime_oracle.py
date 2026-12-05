"""Evaluator-owned bridge from a protected oracle to the runtime gate."""

from pathlib import Path
import hashlib
import json
from subprocess import SubprocessError

from evals.trust import TrustedOracle, run_trusted_oracle
from runtime.evidence import CandidateSnapshot, Freshness, candidate_project_id
from runtime.gate import CheckAttestation, CheckKind, RequiredCheck, SemanticOutcome


MAX_RESULT_BYTES = 8192
SUPPORTED_CHECKS = frozenset({CheckKind.TEST, CheckKind.NEGATIVE})


def _unique_document(pairs):
    document = {}
    for key, value in pairs:
        if key in document:
            raise ValueError("duplicate oracle result key")
        document[key] = value
    return document


def observe_check(
    check: RequiredCheck,
    candidate: CandidateSnapshot,
    *,
    root: Path,
    oracle: TrustedOracle,
    snapshot,
    actor_id: str,
    stage_id: str,
    provider_id: str,
) -> CheckAttestation | None:
    """Run an evaluator-selected oracle. Identity and snapshot are host supplied.

    The evaluator runs only an external, protected oracle. Additional check kinds,
    including independent QA and audit, require their own authenticated adapters.
    """
    if check.kind not in SUPPORTED_CHECKS:
        return None
    try:
        if candidate.link_count or candidate_project_id(root) != candidate.project_id:
            return None
        root = root.resolve(strict=True)
        oracle_path = oracle.path.resolve(strict=True)
        oracle_bindings = [digest for name, _, digest in candidate.bindings if name == "oracle"]
        if oracle_path.is_relative_to(root) or oracle_bindings != [oracle.sha256] or snapshot() != candidate:
            return None
        result = run_trusted_oracle(TrustedOracle(oracle_path, oracle.sha256), root)
        output = result.stdout.encode("utf-8")
        if result.returncode != 0 or len(output) > MAX_RESULT_BYTES or snapshot() != candidate:
            return None
        document = json.loads(output, object_pairs_hook=_unique_document)
        if (type(document) is not dict
                or set(document) != {"version", "check_id", "acceptance_sha256", "outcome"}
                or type(document["version"]) is not int or document["version"] != 1
                or document["check_id"] != check.check_id
                or document["acceptance_sha256"] != check.acceptance_sha256):
            return None
        outcome = SemanticOutcome(document["outcome"])
    except (OSError, RuntimeError, ValueError, TypeError, SubprocessError):
        return None
    return CheckAttestation(
        check.check_id, candidate.fingerprint, check.acceptance_sha256, check.requirement_ids,
        outcome, Freshness.CURRENT, actor_id, stage_id, provider_id,
        ("sha256:" + hashlib.sha256(output).hexdigest(),),
    )
