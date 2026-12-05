from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engineering-core"))

from evals.runtime_oracle import observe_check
from evals.trust import materialize_oracle
from runtime.evidence import CandidateSnapshot, candidate_project_id
from runtime.gate import CheckKind, RequiredCheck, SemanticOutcome


class OracleBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.root = self.work / "candidate"
        self.root.mkdir()
        self.digest = "a" * 64
        self.check = RequiredCheck("verify", self.digest, ("R1",), CheckKind.TEST)
        self.document = {"version": 1, "check_id": "verify", "acceptance_sha256": self.digest, "outcome": "PASS"}

    def sample(self, source, *, check=None, mutate=False, inside=False, foreign=False, links=0):
        oracle = materialize_oracle(self.root if inside else self.work, "protected", source)
        candidate = CandidateSnapshot(
            candidate_project_id(self.work if foreign else self.root),
            self.digest, "f" * 40, self.digest, self.digest, (("oracle", "61", oracle.sha256),), 1, links,
        )
        latest = replace(candidate, head="e" * 40) if mutate else candidate
        snapshots = iter((candidate, latest))
        return observe_check(
            check or self.check, candidate, root=self.root, oracle=oracle,
            snapshot=lambda: next(snapshots), actor_id="oracle", stage_id="s1", provider_id="evaluator",
        )

    def test_protected_semantic_pass_and_failure(self):
        for outcome in SemanticOutcome:
            source = repr(json.dumps(self.document | {"outcome": outcome.value}))
            self.assertEqual(self.sample(f"print({source})").outcome, outcome)

    def test_exit_zero_wrong_acceptance_and_candidate_drift_cannot_pass(self):
        valid = repr(json.dumps(self.document))
        wrong = repr(json.dumps(self.document | {"acceptance_sha256": "b" * 64}))
        self.assertIsNone(self.sample("pass"))
        self.assertIsNone(self.sample(f"print({wrong})"))
        self.assertIsNone(self.sample(f"print({valid})", mutate=True))
        self.assertIsNone(self.sample(f"print({valid})", inside=True))
        self.assertIsNone(self.sample(f"print({valid})", check=replace(self.check, kind=CheckKind.QA)))
        self.assertIsNone(self.sample(f"print({valid})", foreign=True))
        self.assertIsNone(self.sample(f"print({valid})", links=1))
