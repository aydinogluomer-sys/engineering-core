from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sys
from threading import Barrier
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.approval import ActionContext, Approval, ApprovalGate, Category, Risk, Source
from runtime.runner import Invocation


class ApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path.cwd()
        self.invocation = Invocation(root, root, ("python", "--version"), "a" * 64, "b" * 64, 30.0)
        self.context = ActionContext(Category.LOCAL_READ, "c" * 64, True)
        self.approval = Approval(
            "grant-1", self.invocation.fingerprint, self.context.category,
            self.context.candidate_sha256, Source.HOST_POLICY, time.time() + 60,
        )
        self.assess = Mock(return_value=self.context)
        self.lookup = Mock(return_value=self.approval)
        self.gate = ApprovalGate(self.assess, self.lookup)

    def test_exact_grant_consumes_once(self) -> None:
        self.assertTrue(self.gate(self.invocation))
        self.assertFalse(self.gate(self.invocation))

    def test_changed_target_and_arguments_deny_without_consuming_grant(self) -> None:
        for changed in (
            replace(self.invocation, argv=("python", "--help")),
            replace(self.invocation, cwd=self.invocation.cwd / "other"),
            replace(self.invocation, executable_sha256="d" * 64),
            replace(self.invocation, timeout_seconds=1.0),
        ):
            self.assertFalse(self.gate(changed))
        self.assertTrue(self.gate(self.invocation))

    def test_expiry_candidate_and_category_must_match(self) -> None:
        for grant in (
            replace(self.approval, expires_at=time.time() - 1),
            replace(self.approval, expires_at=float("inf")),
            replace(self.approval, candidate_sha256="d" * 64),
            replace(self.approval, category=Category.LOCAL_REVERSIBLE),
        ):
            self.lookup.return_value = grant
            self.assertFalse(self.gate(self.invocation))

    def test_conflicting_reassessment_fails_closed(self) -> None:
        updated = replace(self.context, candidate_sha256="d" * 64)
        self.assess.side_effect = (self.context, updated)
        self.assertFalse(self.gate(self.invocation))

    def test_unknown_action_or_missing_host_enforcement_denies_without_lookup(self) -> None:
        for context in (
            None,
            replace(self.context, category=Category.UNKNOWN),
            replace(self.context, enforcement_confirmed=False),
        ):
            self.assess.return_value = context
            self.assertFalse(self.gate(self.invocation))
        self.lookup.assert_not_called()

    def test_sensitive_categories_and_host_risk_escalation_require_human_authority(self) -> None:
        for context in (
            replace(self.context, category=Category.BILLING),
            replace(self.context, category=Category.PRODUCTION_DEPLOYMENT),
            replace(self.context, assessed_risk=Risk.HIGH),
        ):
            with self.subTest(category=context.category, risk=context.assessed_risk):
                policy_grant = replace(self.approval, category=context.category)
                assess = Mock(return_value=context)
                lookup = Mock(return_value=policy_grant)
                gate = ApprovalGate(assess, lookup)
                self.assertFalse(gate(self.invocation))
                lookup.return_value = replace(policy_grant, source=Source.HUMAN)
                self.assertTrue(gate(self.invocation))

    def test_provider_failure_denies_and_exposes_no_detail(self) -> None:
        self.lookup.side_effect = RuntimeError("private provider diagnostic")
        self.assertIs(self.gate(self.invocation), False)

    def test_concurrent_consumption_has_one_winner(self) -> None:
        ready = Barrier(2)

        def lookup(invocation, context):
            ready.wait(timeout=3)
            return self.approval

        gate = ApprovalGate(self.assess, lookup)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(gate, (self.invocation, self.invocation)))
        self.assertEqual(sorted(outcomes), [False, True])

    def test_full_ledger_does_not_forget_prior_grant(self) -> None:
        with patch("runtime.approval.MAX_CONSUMED_GRANTS", 1):
            self.assertTrue(self.gate(self.invocation))
            self.lookup.return_value = replace(self.approval, approval_id="grant-2")
            self.assertFalse(self.gate(self.invocation))
            self.lookup.return_value = self.approval
            self.assertFalse(self.gate(self.invocation))


if __name__ == "__main__":
    unittest.main()
