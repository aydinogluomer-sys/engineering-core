import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.continuity import ContextManifest, TeamUnit, assert_disjoint_surfaces, reconcile_handoff, validate_team_plan
from runtime.contract import OperationStatus
from runtime.state import StateStore
from runtime.telemetry import Metrics, metric_totals, record_metrics


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.root = self.directory / "workspace"
        self.root.mkdir()
        self.store = StateStore(self.directory / "state", self.root)

    def test_context_dedup_limit_and_staleness(self):
        path = self.root / "source.py"
        path.write_bytes(b"first\n")
        manifest = ContextManifest(self.root, max_bytes=12, max_lines=1)
        entry = manifest.record("source.py", 1, 1, "focused test")
        self.assertIs(manifest.record("source.py", 1, 1, "same source"), entry)
        self.assertFalse(manifest.stale(entry))
        with self.assertRaises(ValueError):
            manifest.record("source.py", 1, 2, "too many lines")
        path.write_bytes(b"second\n")
        self.assertTrue(manifest.stale(entry))

    def test_handoff_identity_candidate_and_provenance_fail_closed(self):
        digest = "a" * 64
        current = self.store.initialize({"candidate_hash": digest, "spec_hash": digest, "objective": "continue"})
        args = {"project_id": current.project_id, "revision": current.revision,
                "candidate_sha256": digest, "spec_sha256": digest, "authenticate": lambda *_: True}
        raw = self.store.export()
        self.assertEqual(reconcile_handoff(raw, **args)["verification_status"], "UNVERIFIED")
        for changes in ({"revision": current.revision + 1}, {"project_id": "other"},
                        {"candidate_sha256": "b" * 64}, {"authenticate": lambda *_: False}):
            with self.assertRaises(ValueError):
                reconcile_handoff(raw, **(args | changes))
        forged = json.loads(raw) | {"authority": "untrusted"}
        with self.assertRaises(ValueError):
            reconcile_handoff(json.dumps(forged).encode(), **args)
        self.assertEqual(self.store.show(), current)

    def test_metrics_opt_in_retention_and_unknown_tokens(self):
        sample = Metrics("capabilities", OperationStatus.OK, 17)
        self.assertFalse(record_metrics(self.store, sample))
        self.assertFalse(record_metrics(self.store, sample, enabled=True))
        self.assertFalse(self.store.path.exists())
        current = self.store.initialize({"objective": "verify"})
        self.assertFalse(record_metrics(self.store, Metrics("prompt text", OperationStatus.OK, 1), enabled=True))
        with patch("runtime.telemetry.RETENTION_ROWS", 2):
            for _ in range(3):
                self.assertTrue(record_metrics(self.store, sample, enabled=True))
        self.assertEqual(metric_totals(self.store), ())
        total, = metric_totals(self.store, enabled=True)
        self.assertEqual(total["samples"], 2)
        self.assertEqual(total["duration_ms"], 34)
        self.assertIsNone(total["observed_tokens"])
        self.assertEqual(self.store.show(), current)

    def test_team_plan_coverage_cycles_and_parallel_surfaces(self):
        code = TeamUnit((), ("R1",), ("src",))
        test = TeamUnit(("code",), ("R2",), ("tests",))
        self.assertEqual(validate_team_plan({"test": test, "code": code}, frozenset({"R1", "R2"})), ("code", "test"))
        assert_disjoint_surfaces((code, test))
        with self.assertRaises(ValueError):
            assert_disjoint_surfaces((code, TeamUnit((), ("R2",), ("SRC/module.py",))))
        with self.assertRaises(ValueError):
            validate_team_plan({"test": test}, frozenset({"R2"}))
        with self.assertRaises(ValueError):
            validate_team_plan({"test": test, "code": TeamUnit(("test",), ("R1",), ("src",))},
                               frozenset({"R1", "R2"}))
