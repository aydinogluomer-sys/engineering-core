from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.approval import Risk
from runtime.capabilities import CapabilityStatus
from runtime.contract import VerificationStatus
from runtime.evidence import CandidateSnapshot, Freshness
from runtime.gate import (
    CheckAttestation, CheckKind, CheckStatus, GateContext, GateKind, GatePolicy,
    RequiredCheck, SemanticOutcome, evaluate_gate,
)


DIGEST = "a" * 64


class GateTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = CandidateSnapshot(
            DIGEST, DIGEST, "f" * 40, DIGEST, DIGEST,
            tuple((key, "6162", DIGEST) for key in ("spec", "policy", "check_config", "oracle")), 4,
        )
        self.test = RequiredCheck("test", DIGEST, ("R1",), CheckKind.TEST)
        self.qa = replace(self.test, check_id="qa", kind=CheckKind.QA)
        self.policy = GatePolicy(1, GateKind.PHASE, DIGEST, DIGEST, DIGEST, DIGEST,
                                 ("R1",), (self.test, self.qa), Risk.MEDIUM)
        self.context = GateContext(Risk.MEDIUM, True, True, (), ("writer",))

    def authenticated(self, check, current):
        fingerprint = current.fingerprint
        return CheckAttestation(check.check_id, fingerprint, DIGEST, check.requirement_ids,
                                SemanticOutcome.PASS, Freshness.CURRENT, "reviewer",
                                check.check_id, "trusted-host", ("record",), fingerprint, fingerprint)

    def decide(self, adapter=None, *, policy=None, context=None, current=None):
        return evaluate_gate(policy or self.policy, current or self.snapshot, context or self.context, adapter)

    def test_verified_requires_current_semantic_and_independent_proof(self):
        report = self.decide(self.authenticated)
        self.assertEqual(report.verdict, VerificationStatus.VERIFIED)
        self.assertEqual(report.to_response().exit_code, 0)
        self.assertEqual([row.status for row in report.checks], [CheckStatus.PASS, CheckStatus.PASS])

    def test_missing_and_stale_proof_stay_unverified(self):
        for proof in (None, replace(self.authenticated(self.test, self.snapshot), freshness=Freshness.STALE)):
            report = self.decide(lambda check, current: proof if check == self.test else self.authenticated(check, current))
            self.assertEqual(report.verdict, VerificationStatus.UNVERIFIED)

    def test_semantic_failure_is_distinct_from_authority_denial(self):
        def authenticate(check, candidate):
            proof = self.authenticated(check, candidate)
            return replace(proof, outcome=SemanticOutcome.FAIL) if check == self.test else proof

        report = self.decide(authenticate)
        self.assertEqual(report.verdict, VerificationStatus.FAILED)
        self.assertNotEqual(report.to_response().exit_code, 0)

        calls = []

        def forbidden(*args):
            calls.append(args)

        denied = self.decide(forbidden, context=replace(self.context, action_allowed=False))
        self.assertEqual(denied.verdict, VerificationStatus.BLOCKED)
        self.assertEqual(calls, [])
        self.assertTrue(all(row.reason == "trusted gate authority unavailable" for row in denied.checks))

    def test_rejects_incomplete_policy_forged_receipts_and_writer_qa(self):
        for policy in (
            replace(self.policy, requirements=("R1", "R2")),
            replace(self.policy, checks=(self.test, self.test)),
            replace(self.policy, kind=GateKind.RELEASE),
            replace(self.policy, checks=(self.test,)),
        ):
            self.assertEqual(self.decide(self.authenticated, policy=policy).verdict, VerificationStatus.BLOCKED)
        self.assertEqual(self.decide(lambda *_: {"outcome": "PASS"}).verdict, VerificationStatus.BLOCKED)
        self.assertEqual(self.decide().verdict, VerificationStatus.BLOCKED)
        self.assertEqual(self.decide(self.authenticated, context=replace(
            self.context, writer_ids=("reviewer",),
        )).verdict, VerificationStatus.BLOCKED)

    def test_unavailable_required_capability_and_wrong_policy_binding_block(self):
        check = replace(self.test, capability="protected-ci")
        policy = replace(self.policy, checks=(check, self.qa))
        context = replace(self.context, capabilities=(("protected-ci", CapabilityStatus.UNKNOWN),))
        self.assertEqual(self.decide(self.authenticated, policy=policy, context=context).verdict, VerificationStatus.BLOCKED)
        self.assertEqual(self.decide(self.authenticated, policy=replace(
            self.policy, oracle_sha256="b" * 64,
        )).verdict, VerificationStatus.BLOCKED)

    def test_two_key_requires_paired_coverage_and_acceptance(self):
        for policy in (
            replace(self.policy, checks=(self.qa,)),
            replace(self.policy, checks=(self.test, replace(self.qa, acceptance_sha256="b" * 64))),
            replace(self.policy, requirements=("R1", "R2"),
                    checks=(replace(self.test, requirement_ids=("R1", "R2")), self.qa)),
        ):
            self.assertEqual(self.decide(self.authenticated, policy=policy).verdict, VerificationStatus.BLOCKED)

    def test_release_audit_requires_distinct_actor_and_live_authority(self):
        checks = tuple(replace(self.test, check_id=kind.value, kind=kind) for kind in (
            CheckKind.COVERAGE, CheckKind.QA, CheckKind.AUDIT, CheckKind.NEGATIVE,
            CheckKind.INTEGRATION, CheckKind.PROTECTED_CI, CheckKind.LIVE,
        ))
        release = replace(self.policy, kind=GateKind.RELEASE, checks=checks, require_live=True)
        self.assertEqual(self.decide(self.authenticated, policy=release).verdict, VerificationStatus.BLOCKED)

        def separate(check, candidate):
            return replace(self.authenticated(check, candidate), actor_id=check.check_id)

        live = replace(self.context, live_authorized=True)
        self.assertEqual(self.decide(self.authenticated, policy=release, context=live).verdict, VerificationStatus.BLOCKED)
        self.assertEqual(self.decide(separate, policy=release, context=live).verdict, VerificationStatus.VERIFIED)
